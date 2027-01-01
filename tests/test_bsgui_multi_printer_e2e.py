#!/usr/bin/env python3
"""Tier 1 fast headless multi-printer bsgui E2E suite (AC-1 through AC-6).

Exercises the REAL right-hand call stack:
  gui/server.py:_run_action -> printjob.py / bambu_connect.py / device.py / cloud.py / bsapp.py
  and cloud/bambu_cloud.py:watch -> cloud/status_store.py

Zero hardcoded P1S assumptions: derives the full N x N ordered model product directly from
`bambu_core.printer_specs.PRINTER_SPECS` (16 x 16 = 256 ordered pairs including same-model
distinct-identity pairs), runs against a stateful fake Studio & Bambu Connect window simulator
with poisoned non-target telemetry, and runs in <3 seconds on macOS/Linux/Windows CI.
"""
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from unittest import mock

from PIL import Image

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from bambu_core import printer_specs
from cloud import bambu_cloud, status_store
from gui import bambu_connect, bsapp, cloud as gui_cloud, device, i18n, ocr_ui, printjob, server as gui_server
from sim import virtual_cloud as vc


def _make_min_save_3mf(path, plate_name="Plate 1", orca=False):
    """Create a valid minimal --min-save .gcode.3mf fixture for Studio or OrcaSlicer/Bambu Connect."""
    creator = "OrcaSlicer" if orca else "BambuStudio"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", "; HEADER_BLOCK_START\n; total layer number: 5\nG28\nM400\n")
        zf.writestr(
            "Metadata/slice_info.config",
            f"<config><header><header_item key=\"X-BBL-Client-Type\" value=\"{creator}\"/></header>"
            f"<plate><metadata key=\"index\" value=\"1\"/><metadata key=\"name\" value=\"{plate_name}\"/>"
            f"<metadata key=\"prediction\" value=\"600\"/><metadata key=\"weight\" value=\"12.5\"/></plate></config>",
        )
        zf.writestr(
            "Metadata/model_settings.config",
            f"<config><plate><metadata key=\"plater_id\" value=\"1\"/><metadata key=\"plater_name\" value=\"{plate_name}\"/></plate></config>",
        )
        zf.writestr("3D/3dmodel.model", f"<model><metadata name=\"Application\">{creator}</metadata></model>")
        im = Image.new("RGB", (64, 64), (30, 120, 200))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        zf.writestr("Metadata/plate_1.png", buf.getvalue())


def _make_studio_image(width=1920, height=964, online=True, state="idle", lamp_on=False):
    """Build a synthetic Studio Device-tab frame with accurate Wi-Fi icon, pause icon, and lamp pixels."""
    im = Image.new("RGB", (width, height), (36, 36, 38))
    # Wi-Fi status icon box in sidebar (~x=195..220, y=108..124)
    icon_col = (0, 174, 66) if online else (235, 130, 20)
    for x in range(198, 214):
        for y in range(110, 124):
            im.putpixel((x, y), icon_col)
    # Pause/resume icon near Control header (Control at x=1360, y=95 -> pause around (1210, 210))
    if state == "running":
        for x in range(1205, 1218):
            for y in range(205, 218):
                im.putpixel((x, y), (240, 140, 20))  # orange bars
    elif state == "paused":
        for x in range(1205, 1218):
            for y in range(205, 218):
                im.putpixel((x, y), (0, 180, 70))    # green triangle
    return im


class _StatefulStudioSim:
    """Stateful fake Bambu Studio window where clicking the printer dropdown mutates active printer & state."""

    def __init__(self, printers, selected_name, send_dialog_printer=None):
        # printers: dict[name -> {"model": str, "online": bool, "state": "idle"|"running"|"paused", "lamp": bool, "bed": int, "nozzle": int}]
        self.printers = {k: dict(v) for k, v in printers.items()}
        self.selected = selected_name
        self.dropdown_open = False
        self.send_dialog_open = False
        self.send_dialog_printer = send_dialog_printer or selected_name
        self.actions_applied = []
        self.send_clicks = 0
        self.pid = 424242
        self.wid = 9001

    def current(self):
        return self.printers[self.selected]

    def sidebar_words(self):
        cur = self.current()
        words = [
            ("Device", (310, 10, 370, 30)),
            ("Preview", (220, 10, 290, 30)),
            ("Prepare", (130, 10, 200, 30)),
            (f"> {self.selected}", (24, 108, 175, 126)),
            ("Status", (24, 175, 90, 195)),
            ("Camera", (260, 108, 330, 126)),
            ("Control", (1360, 88, 1440, 108)),
            ("Lamp", (1465, 380, 1510, 398)),
            ("Print plate", (1730, 48, 1840, 72)),
            ("Total time: 10m", (1620, 90, 1760, 110)),
        ]
        if not cur["online"]:
            words.append(("Failed to connect to the printer", (16, 72, 240, 92)))
        return words

    def dropdown_rows(self):
        rows = []
        y = 148
        for name, info in self.printers.items():
            suffix = "Offline" if not info["online"] else ("Printing" if info["state"] == "running" else "Idle")
            rows.append((f"{name} {suffix}", (20, y, 210, y + 22)))
            y += 30
        return rows

    def click(self, x, y, origin=None, pid=None):
        ox, oy = origin or (0, 0)
        gx, gy = x + ox, y + oy
        # Clicking sidebar printer selector opens dropdown
        if 15 <= gx <= 200 and 100 <= gy <= 135:
            self.dropdown_open = True
            return
        if self.dropdown_open:
            for idx, (name, _info) in enumerate(self.printers.items()):
                ry0 = 148 + idx * 30
                if ry0 - 6 <= gy <= ry0 + 26:
                    self.selected = name
                    self.dropdown_open = False
                    return
            self.dropdown_open = False
            return


class TestBsguiMultiPrinterE2E(unittest.TestCase):
    """AC-1..AC-6 comprehensive headless multi-printer verification."""

    def test_ac1_per_serial_telemetry_isolation_pinned_primary_and_same_model_disambiguation(self):
        """AC-1: Per-serial isolation, pinned top-level primary, and same-model two-printer disambiguation."""
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            printers_cfg = os.path.join(td, "printers.json")
            status_path = os.path.join(td, "cloud-status.json")
            with open(printers_cfg, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "printers": [
                            {"id": "h2d-main", "name": "Studio H2D", "model": "H2D", "serial": "09400A000000001"},
                            {"id": "p3c-work", "name": "Workshop P3C", "model": "P3C", "serial": "33100A000000001"},
                            {"id": "p3c-gar", "name": "Garage P3C", "model": "P3C", "serial": "33100A000000002"},
                            {"id": "x1c-solo", "name": "Lab X1C", "model": "X1C", "serial": "00M00A000000001"},
                        ]
                    },
                    fh,
                )
            payload = {
                "connected": True,
                "device_id": "09400A000000001",
                "at": now,
                "token_expires_at": now + 86400 * 30,
                "print": {"dev_id": "09400A000000001", "gcode_state": "RUNNING", "subtask_name": "h2d_job.gcode.3mf"},
                "devices": {
                    "09400A000000001": {
                        "connected": True,
                        "device_id": "09400A000000001",
                        "at": now,
                        "print": {"dev_id": "09400A000000001", "gcode_state": "RUNNING", "subtask_name": "h2d_job.gcode.3mf"},
                    },
                    "33100A000000001": {
                        "connected": True,
                        "device_id": "33100A000000001",
                        "at": now,
                        "print": {"dev_id": "33100A000000001", "gcode_state": "IDLE", "subtask_name": ""},
                    },
                    "33100A000000002": {
                        "connected": True,
                        "device_id": "33100A000000002",
                        "at": now,
                        "print": {"dev_id": "33100A000000002", "gcode_state": "PAUSE", "subtask_name": "gar_job.gcode.3mf"},
                    },
                },
            }
            with open(status_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)

            with mock.patch.dict(os.environ, {"BAMBUILD_HOME": td, "BAMBU_CLOUD_STATUS": status_path}):
                # Exact reads isolate per serial
                r_h2d = gui_cloud.read_for_printer("Studio H2D", "H2D", now=now)
                r_w = gui_cloud.read_for_printer("Workshop P3C", "P3C", now=now)
                r_g = gui_cloud.read_for_printer("Garage P3C", "P3C", now=now)
                r_x = gui_cloud.read_for_printer("Lab X1C", "X1C", now=now)
                self.assertEqual(r_h2d["state"], "RUNNING")
                self.assertEqual(r_w["state"], "IDLE")
                self.assertEqual(r_g["state"], "PAUSE")
                self.assertIsNone(r_x, "Missing device must fail closed (None), never returning H2D RUNNING")

                # Ambiguous same-model query without unique custom name MUST fail closed (None)
                self.assertIsNone(gui_cloud.read_for_printer("P3C", "P3C", now=now))
                self.assertIsNone(gui_cloud.read_for_printer(None, "P3C", now=now))
                self.assertIsNone(gui_cloud.read_for_printer("Unknown P3C", "P3C", now=now))

                # Exact name with conflicting recognized model MUST fail closed (None)
                self.assertIsNone(gui_cloud.read_for_printer("Workshop P3C", "H2D", now=now))

                # Unique single-model fallback works when only one printer of that model exists
                self.assertEqual(gui_cloud.read_for_printer("H2D", "H2D", now=now)["state"], "RUNNING")
                self.assertEqual(gui_cloud.read_for_printer(None, "H2D", now=now)["state"], "RUNNING")

                # resolve_unique_printer_name_for_model resolves unique H2D, fails closed on ambiguous P3C,
                # punctuation-only names ('.'), and duplicate normalized labels across different models
                self.assertEqual(gui_cloud.resolve_unique_printer_name_for_model("H2D"), "Studio H2D")
                self.assertIsNone(gui_cloud.resolve_unique_printer_name_for_model("P3C"))
                with open(printers_cfg, "w", encoding="utf-8") as fh:
                    json.dump(
                        {"printers": [
                            {"id": "dot", "name": ".", "model": "A1_MINI", "serial": "030A"},
                            {"id": "dup1", "name": "Main", "model": "X1C", "serial": "00MA"},
                            {"id": "dup2", "name": "main!", "model": "H2S", "serial": "093A"},
                        ]},
                        fh,
                    )
                self.assertIsNone(gui_cloud.resolve_unique_printer_name_for_model("A1_MINI"))
                self.assertIsNone(gui_cloud.resolve_unique_printer_name_for_model("X1C"))
                self.assertIsNone(gui_cloud.resolve_unique_printer_name_for_model("H2S"))

                # list_fresh_devices returns all 3 fresh devices
                fresh = status_store.list_fresh_devices(path=status_path, now=now)
                self.assertEqual(set(fresh.keys()), {"09400A000000001", "33100A000000001", "33100A000000002"})

    def test_ac1_real_multi_device_watch_against_virtual_cloud_pushall_and_pinned_primary(self):
        """AC-1: Run real cloud.bambu_cloud.watch() against VirtualBambuCloud with 2 quiet bound devices."""
        with tempfile.TemporaryDirectory() as td:
            vcloud = vc.VirtualBambuCloud(uid="900011122", access_token="sim_watch_tok_01", cert_dir=os.path.join(td, "certs"))
            dev_a = vcloud.add_printer(model="H2D", name="Primary H2D", serial="09400W000000001", online=True)
            dev_b = vcloud.add_printer(model="P3C", name="Secondary P3C", serial="33100W000000002", online=True)
            dev_a.state.gcode_state = "IDLE"
            dev_b.state.gcode_state = "RUNNING"
            dev_b.state.subtask_name = "p3c_active.gcode.3mf"
            vcloud.start()
            try:
                tok_path = vcloud.write_token_file(os.path.join(td, "cloud-token.json"))
                status_path = os.path.join(td, "cloud-status.json")
                stop_ev = threading.Event()
                env_patch = dict(vcloud.env_vars(token_path=tok_path), BAMBU_CLOUD_STATUS=status_path)
                with mock.patch.dict(os.environ, env_patch):
                    t = threading.Thread(target=bambu_cloud.watch, kwargs={"stop_event": stop_ev, "max_runtime_s": 8.0}, daemon=True)
                    t.start()
                    deadline = time.time() + 6.0
                    doc = None
                    while time.time() < deadline:
                        doc = status_store.read_status_json(status_path)
                        devs = (doc or {}).get("devices") or {}
                        a_st = ((devs.get(dev_a.serial) or {}).get("print") or {}).get("gcode_state")
                        b_st = ((devs.get(dev_b.serial) or {}).get("print") or {}).get("gcode_state")
                        if a_st == "IDLE" and b_st == "RUNNING":
                            break
                        time.sleep(0.15)
                    stop_ev.set()
                    t.join(timeout=4.0)

                self.assertIsNotNone(doc, "watch must persist cloud-status.json")
                devs = doc.get("devices") or {}
                self.assertEqual(((devs.get(dev_a.serial) or {}).get("print") or {}).get("gcode_state"), "IDLE")
                self.assertEqual(((devs.get(dev_b.serial) or {}).get("print") or {}).get("gcode_state"), "RUNNING")
                # Legacy top-level projection MUST stay strictly pinned to primary dev_a (never rotated to dev_b!)
                self.assertEqual(doc.get("device_id"), dev_a.serial)
                self.assertEqual((doc.get("print") or {}).get("gcode_state"), "IDLE")
                self.assertNotEqual((doc.get("print") or {}).get("subtask_name"), "p3c_active.gcode.3mf")
            finally:
                vcloud.stop()

    def test_ac2_exhaustive_all_16x16_model_pairs_and_states_with_poisoned_cloud(self):
        """AC-2: Full product of ALL PRINTER_SPECS ordered pairs x ALL 3 source states (16x16x3=768) through
        real gui_server._run_action across all 12 bsgui commands + same-model custom vs bare model check."""
        models = sorted(printer_specs.PRINTER_SPECS.keys())
        self.assertGreaterEqual(len(models), 16, "Expected full PRINTER_SPECS registry")
        src_states = ("offline", "idle", "running")
        now = time.time()
        executed_cases = 0
        commands_seen = set()

        with tempfile.TemporaryDirectory() as td:
            printers_cfg = os.path.join(td, "printers.json")
            status_path = os.path.join(td, "cloud-status.json")
            studio_3mf = os.path.join(td, "studio_part.gcode.3mf")
            orca_3mf = os.path.join(td, "orca_part.gcode.3mf")
            _make_min_save_3mf(studio_3mf, plate_name="Plate 1", orca=False)
            _make_min_save_3mf(orca_3mf, plate_name="Plate 1", orca=True)
            poison_serial = "99900P000000999"
            with open(status_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "connected": True,
                        "device_id": poison_serial,
                        "at": now,
                        "print": {"dev_id": poison_serial, "gcode_state": "RUNNING", "subtask_name": "poison.gcode.3mf"},
                        "devices": {
                            poison_serial: {
                                "connected": True,
                                "device_id": poison_serial,
                                "at": now,
                                "print": {"dev_id": poison_serial, "gcode_state": "RUNNING", "subtask_name": "poison.gcode.3mf"},
                            }
                        },
                    },
                    fh,
                )

            all_12_cmds = [
                ("light", {"on": True}, "set_light"),
                ("temp", {"which": "bed", "c": 60}, "set_temp"),
                ("speed", {"level": "standard"}, "set_speed"),
                ("pause", {}, "pause"),
                ("resume", {}, "resume"),
                ("stop", {}, "stop"),
                ("load", {"slot": 0}, "load"),
                ("unload", {"slot": 0}, "unload"),
                ("ams-get", {"slot": 0}, "ams_get"),
                ("ams-set", {"slot": 0, "colour": "FFFFFF"}, "ams_set"),
                ("print_studio", {"file": studio_3mf, "pre_sliced": True}, None),
                ("print_connect", {"file": orca_3mf, "transport": "bambu_connect"}, None),
            ]
            RealDevice = device.Device

            with mock.patch.dict(os.environ, {"BAMBUILD_HOME": td, "BAMBU_CLOUD_STATUS": status_path}), \
                 mock.patch.object(gui_server.bsapp, "ensure_unlocked"), \
                 mock.patch.object(gui_server.evidence, "run") as _mock_ev, \
                 mock.patch.object(device.tabs, "ensure"), \
                 mock.patch.object(device.bsapp, "Foreground"), \
                 mock.patch.object(device.time, "sleep"):
                _mock_ev.return_value.__enter__.return_value = mock.Mock(dir=td, data={"claim": "ok"})
                _mock_ev.return_value.__exit__.return_value = False

                for i, src_m in enumerate(models):
                    for j, dst_m in enumerate(models):
                        src_name = f"Bench {src_m}"
                        dst_name = f"Target {dst_m}"
                        with open(printers_cfg, "w", encoding="utf-8") as fh:
                            json.dump(
                                {
                                    "printers": [
                                        {"id": "src", "name": src_name, "model": src_m, "serial": f"S{i:02d}000000000001"},
                                        {"id": "dst", "name": dst_name, "model": dst_m, "serial": f"D{j:02d}000000000002"},
                                        {"id": "poison", "name": "Poison Printer", "model": "X1E", "serial": poison_serial},
                                    ]
                                },
                                fh,
                            )
                        for s_idx, src_state in enumerate(src_states):
                            cmd_key, extra_args, method_name = all_12_cmds[executed_cases % len(all_12_cmds)]
                            commands_seen.add(cmd_key)
                            sim = _StatefulStudioSim(
                                {
                                    src_name: {"model": src_m, "online": src_state != "offline", "state": "idle" if src_state == "offline" else src_state},
                                    dst_name: {"model": dst_m, "online": True, "state": "idle"},
                                },
                                selected_name=src_name,
                            )

                            def _make_dev(printer_name=None, printer_model=None, _sim=sim, _m=method_name):
                                d = RealDevice.__new__(RealDevice)
                                d.printer_name = printer_name
                                d.printer_model = printer_model
                                d.pid = _sim.pid
                                d.wid = _sim.wid
                                d._catalog = i18n.studio("en")

                                def _refresh():
                                    cur = _sim.current()
                                    d.im = _make_studio_image(online=cur["online"], state=cur["state"])
                                    d.words = _sim.sidebar_words()
                                    return d.im

                                d.refresh = _refresh
                                d.all_windows = lambda: []
                                d._find_printer_in_list = lambda exp, expected_model=None, anchor_box=None: (
                                    device._pick_printer_row(_sim.dropdown_rows(), exp, expected_model=expected_model),
                                    None,
                                )
                                if _m:
                                    setattr(d, _m, lambda *a, **kw: {"dry_run": True, "selected": _sim.selected, "cloud": d._cloud_read()})
                                d.refresh()
                                return d

                            args = dict(extra_args, printer_name=dst_name, printer_model=dst_m)
                            if cmd_key == "print_studio":
                                def _fake_studio_send(path, **kw):
                                    d = _make_dev(printer_name=kw.get("printer_name"), printer_model=kw.get("printer_model"))
                                    d.show_device_tab(printer_name=kw.get("printer_name"), printer_model=kw.get("printer_model"))
                                    d.verify_selected_printer(kw.get("printer_name"), expected_model=kw.get("printer_model"))
                                    self.assertIsNone(d._cloud_read())
                                    return {"dry_run": True, "selected": sim.selected}

                                with mock.patch.object(gui_server.printjob, "send", side_effect=_fake_studio_send), \
                                     mock.patch.object(device.bsapp, "click", side_effect=sim.click):
                                    code, res = gui_server._run_action("print", args, dry=True)
                            elif cmd_key == "print_connect":
                                def _fake_conn_send(path, **kw):
                                    self.assertEqual(kw.get("printer_name"), dst_name)
                                    self.assertEqual(kw.get("printer_model"), dst_m)
                                    self.assertIsNone(gui_cloud.read_for_printer(dst_name, dst_m))
                                    sim.selected = dst_name
                                    return {"dry_run": True, "selected": dst_name}

                                with mock.patch.object(gui_server.bambu_connect, "send", side_effect=_fake_conn_send):
                                    code, res = gui_server._run_action("print", args, dry=True)
                            else:
                                with mock.patch.object(gui_server.device, "Device", side_effect=_make_dev), \
                                     mock.patch.object(device.bsapp, "click", side_effect=sim.click):
                                    code, res = gui_server._run_action(cmd_key, args, dry=True)

                            self.assertEqual(code, 0, f"Failed {src_m}({src_state})->{dst_m} via {cmd_key}: {res}")
                            self.assertEqual(sim.selected, dst_name)
                            executed_cases += 1

                # Extra Studio custom-vs-bare same-model check: parked on bare "P3C" while targeting "Workshop P3C" MUST switch!
                sim_same = _StatefulStudioSim(
                    {
                        "P3C": {"model": "P3C", "online": True, "state": "idle"},
                        "Workshop P3C": {"model": "P3C", "online": True, "state": "idle"},
                    },
                    selected_name="P3C",
                )
                d_same = RealDevice.__new__(RealDevice)
                d_same.printer_name = "Workshop P3C"
                d_same.printer_model = "P3C"
                d_same.pid = sim_same.pid
                d_same.wid = sim_same.wid
                d_same._catalog = i18n.studio("en")
                d_same.refresh = lambda: (setattr(d_same, "im", _make_studio_image(online=True)), setattr(d_same, "words", sim_same.sidebar_words()))[0]
                d_same.all_windows = lambda: []
                d_same._find_printer_in_list = lambda exp, expected_model=None, anchor_box=None: (
                    device._pick_printer_row(sim_same.dropdown_rows(), exp, expected_model=expected_model), None
                )
                d_same.refresh()
                # Before switching, verify_selected_printer("Workshop P3C", "P3C") MUST fail closed on bare "P3C"!
                with self.assertRaises(bsapp.GuiError):
                    d_same.verify_selected_printer("Workshop P3C", expected_model="P3C")
                # select_printer MUST actually switch from bare "P3C" to "Workshop P3C"!
                with mock.patch.object(device.bsapp, "click", side_effect=sim_same.click):
                    d_same.select_printer("Workshop P3C", expected_model="P3C")
                self.assertEqual(sim_same.selected, "Workshop P3C")

                # Model-only gui_server._run_action with ambiguous model MUST fail closed with exit 4
                with open(printers_cfg, "w", encoding="utf-8") as fh:
                    json.dump(
                        {"printers": [
                            {"id": "p1", "name": "Workshop P3C", "model": "P3C", "serial": "331A"},
                            {"id": "p2", "name": "Garage P3C", "model": "P3C", "serial": "331B"},
                        ]},
                        fh,
                    )
                code_amb, res_amb = gui_server._run_action("light", {"on": True, "printer_model": "P3C"}, dry=True)
                self.assertEqual(code_amb, 4, f"Ambiguous model-only dispatch must fail closed: {res_amb}")

        self.assertEqual(executed_cases, (len(models) ** 2) * len(src_states))
        self.assertEqual(len(commands_seen), 12)

    def test_ac2_ac3_all_10_server_actions_switch_before_offline_and_fail_closed_when_target_offline(self):
        """AC-2 & AC-3: Every command in gui/server.py:ACTIONS switches off offline A to B and fails closed on offline B."""
        action_cases = [
            ("light", {"on": True}, "set_light"),
            ("temp", {"which": "bed", "c": 60}, "set_temp"),
            ("speed", {"level": "standard"}, "set_speed"),
            ("pause", {}, "pause"),
            ("resume", {}, "resume"),
            ("stop", {}, "stop"),
            ("load", {"slot": 0}, "load"),
            ("unload", {"slot": 0}, "unload"),
            ("ams-get", {"slot": 0}, "ams_get"),
            ("ams-set", {"slot": 0, "colour": "FFFFFF"}, "ams_set"),
        ]
        self.assertEqual(set(k for k, _, _ in action_cases), set(gui_server.ACTIONS.keys()))

        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            printers_cfg = os.path.join(td, "printers.json")
            status_path = os.path.join(td, "cloud-status.json")
            with open(printers_cfg, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "printers": [
                            {"id": "a", "name": "Desk H2D", "model": "H2D", "serial": "09400X000000001"},
                            {"id": "b", "name": "Studio P3C", "model": "P3C", "serial": "33100X000000002"},
                            {"id": "c", "name": "Rack X1C", "model": "X1C", "serial": "00M00X000000003"},
                        ]
                    },
                    fh,
                )
            # Poison printer C as RUNNING in cloud-status.json while targeting B
            with open(status_path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "connected": True,
                        "device_id": "00M00X000000003",
                        "at": now,
                        "print": {"dev_id": "00M00X000000003", "gcode_state": "RUNNING"},
                        "devices": {
                            "00M00X000000003": {
                                "connected": True,
                                "device_id": "00M00X000000003",
                                "at": now,
                                "print": {"dev_id": "00M00X000000003", "gcode_state": "RUNNING"},
                            }
                        },
                    },
                    fh,
                )

            with mock.patch.dict(os.environ, {"BAMBUILD_HOME": td, "BAMBU_CLOUD_STATUS": status_path}), \
                 mock.patch.object(gui_server.bsapp, "ensure_unlocked"), \
                 mock.patch.object(device.tabs, "ensure"), \
                 mock.patch.object(device.bsapp, "Foreground"), \
                 mock.patch.object(device.time, "sleep"):
                RealDevice = device.Device
                for cmd, extra_args, method_name in action_cases:
                    # 1. Parked on OFFLINE Desk H2D -> targeting ONLINE Studio P3C -> MUST switch and succeed!
                    sim = _StatefulStudioSim(
                        {
                            "Desk H2D": {"model": "H2D", "online": False, "state": "idle"},
                            "Studio P3C": {"model": "P3C", "online": True, "state": "idle"},
                        },
                        selected_name="Desk H2D",
                    )
                    called = []

                    def _make_dev(printer_name=None, printer_model=None, _sim=sim, _m=method_name, _called=called):
                        d = RealDevice.__new__(RealDevice)
                        d.printer_name = printer_name
                        d.printer_model = printer_model
                        d.pid = _sim.pid
                        d.wid = _sim.wid
                        d._catalog = i18n.studio("en")

                        def _refresh():
                            cur = _sim.current()
                            d.im = _make_studio_image(online=cur["online"], state=cur["state"])
                            d.words = _sim.sidebar_words()
                            return d.im

                        d.refresh = _refresh
                        d.all_windows = lambda: []
                        d._find_printer_in_list = lambda exp, expected_model=None, anchor_box=None: (
                            device._pick_printer_row(_sim.dropdown_rows(), exp, expected_model=expected_model),
                            None,
                        )
                        setattr(d, _m, lambda *a, **kw: (_called.append((_sim.selected, d._cloud_read())), {"dry_run": True})[1])
                        d.refresh()
                        return d

                    args = dict(extra_args, printer_name="Studio P3C", printer_model="P3C")
                    with mock.patch.object(gui_server.device, "Device", side_effect=_make_dev), \
                         mock.patch.object(device.bsapp, "click", side_effect=sim.click):
                        code, res = gui_server._run_action(cmd, args, dry=True)
                    self.assertEqual(code, 0, f"ACTIONS[{cmd}] failed when switching from offline H2D to online P3C: {res}")
                    self.assertTrue(res.get("ok"))
                    self.assertEqual(called, [("Studio P3C", None)], f"ACTIONS[{cmd}] must execute on Studio P3C with zero C bleed")

                # 2. AC-3: Parked on ONLINE Desk H2D -> targeting OFFLINE Studio P3C (while C is IDLE in cloud) -> exit 4!
                with open(status_path, "w", encoding="utf-8") as fh:
                    json.dump(
                        {
                            "connected": True,
                            "device_id": "00M00X000000003",
                            "at": now,
                            "print": {"dev_id": "00M00X000000003", "gcode_state": "IDLE"},
                        },
                        fh,
                    )
                sim_off = _StatefulStudioSim(
                    {
                        "Desk H2D": {"model": "H2D", "online": True, "state": "idle"},
                        "Studio P3C": {"model": "P3C", "online": False, "state": "idle"},
                    },
                    selected_name="Desk H2D",
                )
                ran_action = []

                def _make_dev_off(printer_name=None, printer_model=None):
                    d = RealDevice.__new__(RealDevice)
                    d.printer_name = printer_name
                    d.printer_model = printer_model
                    d.pid = sim_off.pid
                    d.wid = sim_off.wid
                    d._catalog = i18n.studio("en")

                    def _refresh():
                        cur = sim_off.current()
                        d.im = _make_studio_image(online=cur["online"], state=cur["state"])
                        d.words = sim_off.sidebar_words()
                        return d.im

                    d.refresh = _refresh
                    d.all_windows = lambda: []
                    d._find_printer_in_list = lambda exp, expected_model=None, anchor_box=None: (
                        device._pick_printer_row(sim_off.dropdown_rows(), exp, expected_model=expected_model),
                        None,
                    )
                    d.set_light = lambda *a, **kw: ran_action.append(True)
                    d.refresh()
                    return d

                with mock.patch.object(gui_server.device, "Device", side_effect=_make_dev_off), \
                     mock.patch.object(device.bsapp, "click", side_effect=sim_off.click):
                    code, res = gui_server._run_action(
                        "light", {"on": True, "printer_name": "Studio P3C", "printer_model": "P3C"}, dry=True
                    )
                self.assertEqual(code, 4, f"Offline target must fail closed with exit 4: {res}")
                self.assertEqual(ran_action, [], "Action must never execute when target printer is offline")

    def test_ac3_ac4_bambu_connect_grouped_rows_same_model_readback_and_offline_fail_closed(self):
        """AC-3 & AC-4: Bambu Connect grouped rows, full-label same-model readback, failed click, and explicit OFFLINE."""
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            f3mf = os.path.join(td, "orca_part.gcode.3mf")
            _make_min_save_3mf(f3mf, plate_name="Plate 1", orca=True)
            printers_cfg = os.path.join(td, "printers.json")
            status_path = os.path.join(td, "cloud-status.json")
            with open(printers_cfg, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "printers": [
                            {"id": "w-p3c", "name": "Workshop P3C", "model": "P3C", "serial": "33100C000000001"},
                            {"id": "g-p3c", "name": "Garage P3C", "model": "P3C", "serial": "33100C000000002"},
                            {"id": "poison", "name": "Main H2D", "model": "H2D", "serial": "09400C000000003"},
                        ]
                    },
                    fh,
                )

            def _write_cloud(w_state="IDLE", g_state="IDLE", h2d_state="IDLE", include_w=True, w_connected=None):
                devs = {
                    "33100C000000002": {"connected": True, "device_id": "33100C000000002", "at": now, "print": {"dev_id": "33100C000000002", "gcode_state": g_state}},
                    "09400C000000003": {"connected": True, "device_id": "09400C000000003", "at": now, "print": {"dev_id": "09400C000000003", "gcode_state": h2d_state}},
                }
                if include_w:
                    wc = (w_state != "OFFLINE") if w_connected is None else bool(w_connected)
                    devs["33100C000000001"] = {"connected": wc, "device_id": "33100C000000001", "at": now, "print": {"dev_id": "33100C000000001", "gcode_state": w_state}}
                with open(status_path, "w", encoding="utf-8") as fh:
                    json.dump(
                        {
                            "connected": True,
                            "device_id": "09400C000000003",
                            "at": now,
                            "print": {"dev_id": "09400C000000003", "gcode_state": h2d_state},
                            "devices": devs,
                        },
                        fh,
                    )

            with mock.patch.dict(os.environ, {"BAMBUILD_HOME": td, "BAMBU_CLOUD_STATUS": status_path}), \
                 mock.patch.object(bambu_connect, "is_available", return_value=True):
                # 1. AC-3: Missing Workshop P3C telemetry while Garage P3C & Main H2D are IDLE -> live send fails closed (exit 4)
                _write_cloud(include_w=False)
                with self.assertRaises(bsapp.GuiError) as cm:
                    bambu_connect.send(f3mf, dry_run=False, printer_name="Workshop P3C", printer_model="P3C")
                self.assertEqual(cm.exception.exit_code, 4)

                # 2. AC-3: Fresh explicit gcode_state="OFFLINE" on Workshop P3C -> live send fails closed (exit 4)
                _write_cloud(w_state="OFFLINE", include_w=True)
                with self.assertRaises(bsapp.GuiError) as cm2:
                    bambu_connect.send(f3mf, dry_run=False, printer_name="Workshop P3C", printer_model="P3C")
                self.assertEqual(cm2.exception.exit_code, 4)

                # 3. AC-4: read_send_modal preserves FULL custom printer name ("Workshop P3C", NOT collapsed to "P3C")
                im = Image.new("RGB", (1200, 800), (245, 245, 245))
                modal_words = [
                    ("Send to print", (360, 140, 500, 165)),
                    ("Workshop", (355, 225, 430, 245)),
                    ("P3C", (435, 225, 470, 245)),
                    ("Idle", (475, 225, 505, 245)),
                    ("Cancel", (720, 610, 775, 635)),
                    ("Send", (800, 610, 855, 635)),
                ]
                with mock.patch.object(bambu_connect.ocr_ui, "extract_slot_chips", return_value=[]), \
                     mock.patch.object(bambu_connect.ocr_ui, "find_binary_toggle", return_value=None):
                    st_modal = bambu_connect.read_send_modal(im, modal_words, catalog=i18n.connect("en"))
                self.assertEqual(st_modal["printer"], "Workshop P3C")
                self.assertTrue(device.printer_names_match("Workshop P3C", st_modal["printer"], expected_model="P3C", strict_custom=True))
                self.assertFalse(device.printer_names_match("Garage P3C", st_modal["printer"], expected_model="P3C", strict_custom=True))
                # Bare model label "P3C" must NOT satisfy strict_custom check for custom name "Workshop P3C"
                self.assertFalse(device.printer_names_match("Workshop P3C", "P3C", expected_model="P3C", strict_custom=True))

                # 4. AC-4: Stateful Bambu Connect dropdown flow — valid click succeeds, stalled click fails closed,
                #    bare model label fails closed for custom printer target (strict_custom=True),
                #    and explicit OFFLINE in dry_run fails closed with exit 4 & zero Send clicks!
                def _run_connect_flow(click_works=True, w_state="IDLE", dry_run=True, initial_selected="Garage P3C"):
                    _write_cloud(w_state=w_state, g_state="RUNNING", h2d_state="RUNNING", include_w=True)
                    ui = {"stage": "import", "selected": initial_selected, "send_clicks": 0, "cancel_clicks": 0}
                    blank = Image.new("RGB", (1200, 800), (245, 245, 245))

                    def _fake_ocr(_im, languages=None):
                        if ui["stage"] == "import":
                            return [("Import file", (450, 260, 560, 285)), ("Import Gcode 3MF", (580, 460, 740, 485))]
                        if ui["stage"] == "preview":
                            return [
                                ("Print", (1020, 140, 1080, 165)),
                                ("Bed type: Textured PEI", (860, 240, 1040, 260)),
                                ("Time: 10m", (860, 280, 960, 300)),
                                ("Weight: 12.5g", (860, 310, 970, 330)),
                            ]
                        if ui["stage"] == "modal":
                            words = [("Send to print", (360, 140, 500, 165))]
                            x_cur = 355
                            for tok in ui["selected"].split():
                                w_tok = max(35, len(tok) * 9)
                                words.append((tok, (x_cur, 225, x_cur + w_tok, 245)))
                                x_cur += w_tok + 5
                            words.extend([
                                ("Idle", (x_cur, 225, x_cur + 30, 245)),
                                ("Cancel", (720, 610, 775, 635)),
                                ("Send", (800, 610, 855, 635)),
                            ])
                            return words
                        return []

                    def _fake_ocr_crop(_im, region, scale=2, languages=None):
                        # Multi-word status-suffixed dropdown rows for two same-model printers
                        return [
                            ("Garage", (355, 265, 415, 285)),
                            ("P3C", (420, 265, 455, 285)),
                            ("Idle", (460, 265, 495, 285)),
                            ("Workshop", (355, 305, 430, 325)),
                            ("P3C", (435, 305, 470, 325)),
                            ("Idle", (475, 305, 505, 325)),
                        ]

                    def _fake_click(x, y, pid=None):
                        if ui["stage"] == "import":
                            ui["stage"] = "preview"
                        elif ui["stage"] == "preview":
                            ui["stage"] = "modal"
                        elif ui["stage"] == "modal":
                            if 300 <= y <= 330 and click_works:
                                ui["selected"] = "Workshop P3C"
                            elif 710 <= x <= 785 and 600 <= y <= 645:
                                ui["cancel_clicks"] += 1
                                ui["stage"] = "closed"
                            elif 790 <= x <= 865 and 600 <= y <= 645:
                                ui["send_clicks"] += 1
                                ui["stage"] = "closed"

                    def _fake_toggle(_im, _words, pat, **kw):
                        if "Timelapse" in str(pat):
                            return {"on": (500, 480), "off": (540, 480), "state": "off"}
                        return {"on": (700, 480), "off": (740, 480), "state": "on"}

                    with mock.patch.object(bambu_connect.bsapp, "ensure_running", return_value=777), \
                         mock.patch.object(bambu_connect.bsapp, "check_frame", return_value=888), \
                         mock.patch.object(bambu_connect.bsapp, "Foreground"), \
                         mock.patch.object(bambu_connect.bsapp, "capture", return_value=blank), \
                         mock.patch.object(bambu_connect.bsapp, "click", side_effect=_fake_click), \
                         mock.patch.object(bambu_connect.bsapp, "save_shot", return_value="shot.png"), \
                         mock.patch.object(bambu_connect.subprocess, "run"), \
                         mock.patch.object(bambu_connect.screen_status, "ocr", side_effect=_fake_ocr), \
                         mock.patch.object(bambu_connect.ocr_ui, "ocr_crop", side_effect=_fake_ocr_crop), \
                         mock.patch.object(bambu_connect.ocr_ui, "extract_slot_chips", return_value=[]), \
                         mock.patch.object(bambu_connect.ocr_ui, "find_binary_toggle", side_effect=_fake_toggle), \
                         mock.patch.object(bambu_connect.time, "sleep"):
                        res = bambu_connect.send(
                            f3mf, dry_run=dry_run, printer_name="Workshop P3C", printer_model="P3C"
                        )
                    return res, ui

                # Valid click switches Garage P3C -> Workshop P3C and succeeds (despite Garage P3C & Main H2D RUNNING!)
                res_ok, ui_ok = _run_connect_flow(click_works=True, w_state="IDLE", dry_run=True)
                self.assertTrue(res_ok.get("dry_run"))
                self.assertEqual(ui_ok["selected"], "Workshop P3C")
                self.assertEqual(ui_ok["send_clicks"], 0)

                # Stalled click (stays on Garage P3C) MUST fail closed (exit 4) instead of matching bare "P3C"
                with self.assertRaises(bsapp.GuiError) as cm_stall:
                    _run_connect_flow(click_works=False, w_state="IDLE", dry_run=True)
                self.assertEqual(cm_stall.exception.exit_code, 4)

                # M8 killer: modal showing bare "P3C" after stalled click MUST fail closed for custom "Workshop P3C" (strict_custom=True!)
                with self.assertRaises(bsapp.GuiError) as cm_bare:
                    _run_connect_flow(click_works=False, w_state="IDLE", dry_run=True, initial_selected="P3C")
                self.assertEqual(cm_bare.exception.exit_code, 4)
                self.assertIn("mismatch", str(cm_bare.exception).lower())

                # Modal initially showing bare "P3C" with working dropdown switches to "Workshop P3C" and succeeds
                res_bare_ok, ui_bare_ok = _run_connect_flow(click_works=True, w_state="IDLE", dry_run=True, initial_selected="P3C")
                self.assertTrue(res_bare_ok.get("dry_run"))
                self.assertEqual(ui_bare_ok["selected"], "Workshop P3C")

                # Explicit OFFLINE report (matching real watcher connected=False + OFFLINE!) in dry_run MUST fail closed (exit 4, zero Send clicks)
                with self.assertRaises(bsapp.GuiError) as cm_off:
                    _run_connect_flow(click_works=True, w_state="OFFLINE", dry_run=True)
                self.assertEqual(cm_off.exception.exit_code, 4)

    def test_ac2_printjob_send_switches_dialog_printer_dropdown_and_fails_closed(self):
        """M6 killer: real printjob.send() switches Send dialog printer dropdown from P1S -> H3C and fails closed on stall."""
        with tempfile.TemporaryDirectory() as td:
            f3mf = os.path.join(td, "studio_part.gcode.3mf")
            _make_min_save_3mf(f3mf, plate_name="Plate 1", orca=False)
            dlg_im = Image.new("RGB", (700, 692), (34, 36, 40))
            pop_im = Image.new("RGB", (240, 140), (34, 36, 40))

            def _run_real_printjob_send(switch_works):
                dlg_state = {"printer": "P1S", "dropdown_open": False, "clicks": []}
                dlg_win = {"id": 333, "x": 100, "y": 50, "w": 700, "h": 692, "layer": 0}
                pop_win = {"id": 444, "x": 230, "y": 282, "w": 240, "h": 140, "layer": 101}

                fake_dev = mock.MagicMock()
                fake_dev.pid = 111
                fake_dev.wid = 222
                fake_dev.im = dlg_im
                fake_dev.words = [("Total time: 10m", (500, 90, 640, 110))]
                fake_dev._cat.return_value = i18n.studio("en")
                fake_dev.find.return_value = {"x": 500, "y": 50, "box": (460, 35, 540, 65)}
                fake_dev.dialog.side_effect = [dlg_win, None]
                fake_dev.all_windows.side_effect = lambda: [pop_win] if dlg_state["dropdown_open"] else []

                def _fake_ocr_window(_w, **_kw):
                    return (
                        dlg_im,
                        [
                            ("Send print job", (20.0, 12.0, 180.0, 32.0)),
                            ("studio_part.gcode_Plate 1", (220.0, 95.0, 480.0, 115.0)),
                            ("Printer", (30.0, 210.0, 95.0, 230.0)),
                            (dlg_state["printer"], (130.0, 208.0, 220.0, 232.0)),
                        ],
                    )

                def _fake_capture(wid):
                    return pop_im if wid == pop_win["id"] else dlg_im

                def _fake_call_ocr(im, **_kw):
                    if im is pop_im:
                        return [
                            ("P1S", (16.0, 14.0, 60.0, 34.0)),
                            ("Idle", (70.0, 14.0, 110.0, 34.0)),
                            ("H3C", (16.0, 56.0, 60.0, 76.0)),
                            ("Idle", (70.0, 56.0, 110.0, 76.0)),
                        ]
                    return []

                def _fake_click(x, y, origin=None, pid=None):
                    dlg_state["clicks"].append((x, y, origin))
                    if origin == (dlg_win["x"], dlg_win["y"]) and 120 <= x <= 230 and 200 <= y <= 240:
                        dlg_state["dropdown_open"] = True
                    elif origin == (pop_win["x"], pop_win["y"]) and 50 <= y <= 82:
                        dlg_state["dropdown_open"] = False
                        if switch_works:
                            dlg_state["printer"] = "H3C"

                with mock.patch.object(printjob.device, "Device", return_value=fake_dev), \
                     mock.patch.object(printjob.cloud, "read_for_printer", return_value=None), \
                     mock.patch.object(printjob, "open_file", return_value={"opened": f3mf}), \
                     mock.patch.object(printjob, "_print_plate_enabled", return_value=True), \
                     mock.patch.object(printjob, "_ocr_window", side_effect=_fake_ocr_window), \
                     mock.patch.object(printjob, "_read_filament_chips", return_value=[]), \
                     mock.patch.object(ocr_ui, "ocr_crop", return_value=[]), \
                     mock.patch.object(ocr_ui, "call_ocr", side_effect=_fake_call_ocr), \
                     mock.patch.object(ocr_ui, "find_binary_toggle", return_value={"state": "off", "on": (200, 520), "off": (240, 520)}), \
                     mock.patch.object(printjob.bsapp, "Foreground"), \
                     mock.patch.object(printjob.bsapp, "click", side_effect=_fake_click), \
                     mock.patch.object(printjob.bsapp, "key"), \
                     mock.patch.object(printjob.bsapp, "capture", side_effect=_fake_capture), \
                     mock.patch.object(printjob.bsapp, "save_shot", return_value="/tmp/s.png"), \
                     mock.patch.object(printjob.time, "sleep"):
                    res = printjob.send(
                        f3mf, plate=1, mapping=[], timelapse=False, bed_leveling=False,
                        dry_run=True, pre_sliced=True, printer_name="H3C", printer_model="H3C",
                    )
                return res, dlg_state

            # 1. Working dropdown: clicks selector, clicks H3C row, succeeds with dialog targeting H3C
            res_ok, st_ok = _run_real_printjob_send(switch_works=True)
            self.assertTrue(res_ok["dry_run"])
            self.assertEqual(res_ok["dialog"]["printer"], "H3C")
            self.assertTrue(
                any(orig == (100, 50) and 120 <= cx <= 230 and 200 <= cy <= 240 for cx, cy, orig in st_ok["clicks"]),
                f"Expected selector dropdown click in {st_ok['clicks']!r}",
            )
            self.assertTrue(
                any(orig == (230, 282) and 50 <= cy <= 82 for cx, cy, orig in st_ok["clicks"]),
                f"Expected H3C dropdown row click in {st_ok['clicks']!r}",
            )

            # 2. Stalled dropdown (does not switch from P1S): MUST fail closed with GuiError(exit_code=4)
            with self.assertRaises(bsapp.GuiError) as cm_stall:
                _run_real_printjob_send(switch_works=False)
            self.assertEqual(cm_stall.exception.exit_code, 4)
            self.assertIn("mismatch", str(cm_stall.exception).lower())

    def test_ac6_bsapp_studio_isolation_pins_no_nsworkspace_fallback_and_open_file_races(self):
        """AC-6: Studio-only BSGUI_PID/BSGUI_DATADIR pins, no NSWorkspace fallback, no open -n, and race refusal."""
        with tempfile.TemporaryDirectory() as td:
            clone_app = os.path.join(td, "BambuStudioSim.app")
            clone_exe = os.path.join(clone_app, "Contents", "MacOS", "BambuStudio")
            os.makedirs(os.path.dirname(clone_exe), exist_ok=True)
            with open(os.path.join(clone_app, "Contents", "Info.plist"), "wb") as fh:
                import plistlib
                plistlib.dump({"CFBundleExecutable": "BambuStudio", "CFBundleIdentifier": "com.bambulab.bambu-studio.simtest"}, fh)
            dd_target = os.path.join(td, "dd-target")
            dd_sibling = os.path.join(td, "dd-sibling")
            sample_file = os.path.join(td, "part.gcode.3mf")
            with open(sample_file, "wb") as fh:
                fh.write(b"PK")

            ps_both = (
                f" 101 /Applications/BambuStudio.app/Contents/MacOS/BambuStudio\n"
                f" 202 {clone_exe} --datadir {dd_target}\n"
                f" 303 {clone_exe} --datadir {dd_sibling}\n"
                f" 404 /Applications/Bambu Connect.app/Contents/MacOS/Bambu Connect\n"
            )
            ps_only_target = f" 202 {clone_exe} --datadir {dd_target}\n"
            ps_only_sibling = f" 303 {clone_exe} --datadir {dd_sibling}\n"
            ps_after_race = f" 202 {clone_exe} --datadir {dd_target}\n 999 {clone_exe}\n"

            class _FakeNSApp:
                def __init__(self, path, pid):
                    self._path = path
                    self._pid = pid
                def bundleURL(self):
                    return mock.Mock(path=lambda: self._path)
                def processIdentifier(self):
                    return self._pid

            live_pid = os.getpid()
            pinned_absent_pid = str(live_pid + 99999)
            fake_ws = mock.Mock()
            fake_ws.runningApplications.return_value = [_FakeNSApp(clone_app, live_pid)]
            fake_nsws = mock.Mock(sharedWorkspace=mock.Mock(return_value=fake_ws))

            self.assertEqual(bsapp._bundle_identifier(clone_app), "com.bambulab.bambu-studio.simtest")

            # 1. Valid pin selects ONLY target PID 202; Connect app ignores Studio pins
            with mock.patch.dict(os.environ, {"BSGUI_APP": clone_app, "BSGUI_PID": "202", "BSGUI_DATADIR": dd_target}), \
                 mock.patch.object(bsapp.subprocess, "run", return_value=mock.Mock(stdout=ps_both)):
                self.assertEqual(bsapp.app_pid(), 202)
                self.assertEqual(bsapp.app_pid("/Applications/Bambu Connect.app"), 404)

            # 2. M9 killer: Absent pinned PID with live NSWorkspace sibling (real live PID!) MUST return None (NO NSWorkspace fallback!)
            # Verify all three isolation pin combinations: BSGUI_PID+BSGUI_DATADIR, BSGUI_PID-only, and BSGUI_DATADIR-only.
            with mock.patch.dict(os.environ, {"BSGUI_APP": clone_app, "BSGUI_PID": pinned_absent_pid, "BSGUI_DATADIR": dd_target}), \
                 mock.patch.object(bsapp, "process_pid", return_value=None), \
                 mock.patch.object(bsapp, "NSWorkspace", fake_nsws):
                self.assertIsNone(bsapp.app_pid(), "Isolated app_pid must NEVER fall back to NSWorkspace sibling")
                with self.assertRaises(bsapp.GuiError):
                    bsapp.ensure_running(timeout=1)

            with mock.patch.dict(os.environ, {"BSGUI_APP": clone_app, "BSGUI_PID": pinned_absent_pid}, clear=False):
                os.environ.pop("BSGUI_DATADIR", None)
                with mock.patch.object(bsapp, "process_pid", return_value=None), \
                     mock.patch.object(bsapp, "NSWorkspace", fake_nsws):
                    self.assertIsNone(bsapp.app_pid(), "BSGUI_PID-only pin must NEVER fall back to NSWorkspace")

            with mock.patch.dict(os.environ, {"BSGUI_APP": clone_app, "BSGUI_DATADIR": dd_target}, clear=False):
                os.environ.pop("BSGUI_PID", None)
                with mock.patch.object(bsapp, "process_pid", return_value=None), \
                     mock.patch.object(bsapp, "NSWorkspace", fake_nsws):
                    self.assertIsNone(bsapp.app_pid(), "BSGUI_DATADIR-only pin must NEVER fall back to NSWorkspace")

            # 3. ensure_running with BSGUI_DATADIR (no BSGUI_PID) launches via Popen([exe, --datadir, dd]) (never open -g -a)
            popen_calls = []
            ps_seq = iter([mock.Mock(stdout=""), mock.Mock(stdout=ps_only_target)])
            with mock.patch.dict(os.environ, {"BSGUI_APP": clone_app, "BSGUI_DATADIR": dd_target}, clear=False):
                os.environ.pop("BSGUI_PID", None)
                with mock.patch.object(bsapp.subprocess, "run", side_effect=lambda *a, **kw: next(ps_seq)), \
                     mock.patch.object(bsapp.subprocess, "Popen", side_effect=lambda argv, **kw: popen_calls.append(argv)), \
                     mock.patch.object(bsapp, "main_window", return_value=(1, {"Width": 1200, "Height": 800})), \
                     mock.patch.object(bsapp.time, "sleep"):
                    got_pid = bsapp.ensure_running(timeout=5)
            self.assertEqual(got_pid, 202)
            self.assertEqual(popen_calls, [[clone_exe, "--datadir", os.path.abspath(dd_target)]])

            # 4. open_studio_file under isolation: valid single PID passes --args --datadir and NEVER -n
            open_cmds = []

            def _run_ok(cmd, **kw):
                if cmd[0] == "/bin/ps":
                    return mock.Mock(stdout=ps_only_target)
                open_cmds.append(cmd)
                return mock.Mock(returncode=0)

            with mock.patch.dict(os.environ, {"BSGUI_APP": clone_app, "BSGUI_PID": "202", "BSGUI_DATADIR": dd_target}), \
                 mock.patch.object(bsapp.subprocess, "run", side_effect=_run_ok):
                bsapp.open_studio_file(202, sample_file)
            self.assertEqual(len(open_cmds), 1)
            self.assertNotIn("-n", open_cmds[0])
            self.assertEqual(open_cmds[0][-3:], ["--args", "--datadir", os.path.abspath(dd_target)])

            # 5. open_studio_file refuses BEFORE open when sibling shares bundle path
            with mock.patch.dict(os.environ, {"BSGUI_APP": clone_app, "BSGUI_PID": "202", "BSGUI_DATADIR": dd_target}), \
                 mock.patch.object(bsapp.subprocess, "run", return_value=mock.Mock(stdout=ps_both)):
                with self.assertRaises(bsapp.GuiError):
                    bsapp.open_studio_file(202, sample_file)

            # 6. open_studio_file detects POST-open sibling spawn race, kills rogue PID 999, and fails closed!
            ps_race_iter = iter([ps_only_target, ps_after_race])
            killed = []

            def _run_race(cmd, **kw):
                if cmd[0] == "/bin/ps":
                    return mock.Mock(stdout=next(ps_race_iter))
                return mock.Mock(returncode=0)

            with mock.patch.dict(os.environ, {"BSGUI_APP": clone_app, "BSGUI_PID": "202", "BSGUI_DATADIR": dd_target}), \
                 mock.patch.object(bsapp.subprocess, "run", side_effect=_run_race), \
                 mock.patch.object(bsapp.os, "kill", side_effect=lambda p, sig: killed.append((p, sig))):
                with self.assertRaises(bsapp.GuiError):
                    bsapp.open_studio_file(202, sample_file)
            # 7. PID-only isolation (BSGUI_PID without BSGUI_DATADIR) MUST fail closed on open_studio_file
            with mock.patch.dict(os.environ, {"BSGUI_APP": clone_app, "BSGUI_PID": "202"}, clear=False):
                os.environ.pop("BSGUI_DATADIR", None)
                with self.assertRaises(bsapp.GuiError):
                    bsapp.open_studio_file(202, sample_file)

            # 8. restore_window under Studio isolation MUST skip `open -a` fallback and return None when AX fails
            restore_runs = []
            with mock.patch.dict(os.environ, {"BSGUI_APP": clone_app, "BSGUI_PID": "202", "BSGUI_DATADIR": dd_target}), \
                 mock.patch.object(bsapp, "AXUIElementCreateApplication", return_value=object()), \
                 mock.patch.object(bsapp, "AXUIElementCopyAttributeValue", return_value=(0, [])), \
                 mock.patch.object(bsapp, "main_window", return_value=None), \
                 mock.patch.object(bsapp, "_ax_hidden", return_value=True), \
                 mock.patch.object(bsapp.time, "sleep"), \
                 mock.patch.object(bsapp.subprocess, "run", side_effect=lambda cmd, **kw: restore_runs.append(cmd)):
                res_rest = bsapp.restore_window(202)
            self.assertIsNone(res_rest)
            self.assertEqual(restore_runs, [], "restore_window must NEVER invoke `open -a` under Studio isolation")

            # 9. P1-6: activate(pid) under BSGUI_PID or BSGUI_DATADIR MUST NEVER invoke `/usr/bin/open -a`
            for env_pin in (
                {"BSGUI_APP": clone_app, "BSGUI_PID": "202"},
                {"BSGUI_APP": clone_app, "BSGUI_DATADIR": dd_target},
                {"BSGUI_APP": clone_app, "BSGUI_PID": "202", "BSGUI_DATADIR": dd_target},
            ):
                act_runs = []
                clean_env = dict(os.environ)
                clean_env.pop("BSGUI_PID", None)
                clean_env.pop("BSGUI_DATADIR", None)
                clean_env.update(env_pin)
                with mock.patch.dict(os.environ, clean_env, clear=True), \
                     mock.patch.object(bsapp, "NSRunningApplication", None), \
                     mock.patch.object(bsapp, "AXUIElementCreateApplication", None), \
                     mock.patch.object(bsapp, "is_front", return_value=False), \
                     mock.patch.object(bsapp, "_bundle_path_for_pid", return_value=clone_app), \
                     mock.patch.object(bsapp.subprocess, "run", side_effect=lambda cmd, **kw: act_runs.append(cmd)):
                    ok_act = bsapp.activate(202, timeout=0.05)
                self.assertFalse(ok_act)
                self.assertEqual(
                    act_runs, [],
                    f"bsapp.activate() must NEVER invoke `/usr/bin/open -a` under {env_pin!r} (got {act_runs!r})",
                )

    def test_r8_p0_1_same_model_custom_name_printjob_send_and_explicit_offline(self):
        """P0-1: Same-model custom names ('Workshop P3C' vs 'Garage P3C') never cross-match in Send dialog;
        dropdown uses _pick_printer_row; explicit OFFLINE fails closed with GuiError(exit_code=4)."""
        with tempfile.TemporaryDirectory() as td:
            f3mf = os.path.join(td, "p3c_part.gcode.3mf")
            _make_min_save_3mf(f3mf, plate_name="Plate 1", orca=False)
            dlg_im = Image.new("RGB", (700, 692), (34, 36, 40))
            pop_im = Image.new("RGB", (260, 140), (34, 36, 40))

            # 1. _read_send_dialog_printer_info preserves full custom name (strips chevron & status, NEVER collapses to "P3C")
            cat_en = i18n.studio("en")
            words_gar = [
                ("Send print job", (20.0, 12.0, 180.0, 32.0)),
                ("Printer", (30.0, 210.0, 95.0, 230.0)),
                ("Garage P3C Idle ▾", (130.0, 208.0, 290.0, 232.0)),
            ]
            pr_lbl, _ = printjob._read_send_dialog_printer_info(dlg_im, words_gar, cat_en)
            self.assertEqual(pr_lbl, "Garage P3C")

            def _run_same_model_send(switch_works, explicit_offline=False):
                dlg_state = {"printer": "Garage P3C Idle ▾", "dropdown_open": False, "clicks": []}
                dlg_win = {"id": 333, "x": 100, "y": 50, "w": 700, "h": 692, "layer": 0}
                pop_win = {"id": 444, "x": 230, "y": 282, "w": 260, "h": 140, "layer": 101}

                fake_dev = mock.MagicMock()
                fake_dev.pid = 111
                fake_dev.wid = 222
                fake_dev.im = dlg_im
                fake_dev.words = [("Total time: 10m", (500, 90, 640, 110))]
                fake_dev._cat.return_value = cat_en
                fake_dev.find.return_value = {"x": 500, "y": 50, "box": (460, 35, 540, 65)}
                fake_dev.dialog.side_effect = [dlg_win, None]
                fake_dev.all_windows.side_effect = lambda: [pop_win] if dlg_state["dropdown_open"] else []

                def _fake_ocr_window(_w, **_kw):
                    return (
                        dlg_im,
                        [
                            ("Send print job", (20.0, 12.0, 180.0, 32.0)),
                            ("p3c_part.gcode_Plate 1", (220.0, 95.0, 480.0, 115.0)),
                            ("Printer", (30.0, 210.0, 95.0, 230.0)),
                            (dlg_state["printer"], (130.0, 208.0, 290.0, 232.0)),
                        ],
                    )

                def _fake_capture(wid):
                    return pop_im if wid == pop_win["id"] else dlg_im

                def _fake_call_ocr(im, **_kw):
                    if im is pop_im:
                        # Put bare "P3C" and "Garage P3C" BEFORE "Workshop P3C" so naive first-match would pick wrong!
                        return [
                            ("P3C Idle", (16.0, 10.0, 120.0, 30.0)),
                            ("Garage P3C Idle", (16.0, 46.0, 180.0, 66.0)),
                            ("Workshop P3C Idle", (16.0, 82.0, 195.0, 102.0)),
                        ]
                    return []

                def _fake_click(x, y, origin=None, pid=None):
                    dlg_state["clicks"].append((x, y, origin))
                    if origin == (dlg_win["x"], dlg_win["y"]) and 120 <= x <= 300 and 200 <= y <= 240:
                        dlg_state["dropdown_open"] = True
                    elif origin == (pop_win["x"], pop_win["y"]) and 76 <= y <= 108:
                        dlg_state["dropdown_open"] = False
                        if switch_works:
                            dlg_state["printer"] = "Workshop P3C Idle ▾"

                with mock.patch.object(printjob.device, "Device", return_value=fake_dev), \
                     mock.patch.object(printjob.cloud, "is_printer_explicitly_offline", return_value=explicit_offline), \
                     mock.patch.object(printjob.cloud, "read_for_printer", return_value=None), \
                     mock.patch.object(printjob, "open_file", return_value={"opened": f3mf}), \
                     mock.patch.object(printjob, "_print_plate_enabled", return_value=True), \
                     mock.patch.object(printjob, "_ocr_window", side_effect=_fake_ocr_window), \
                     mock.patch.object(printjob, "_read_filament_chips", return_value=[]), \
                     mock.patch.object(ocr_ui, "ocr_crop", return_value=[]), \
                     mock.patch.object(ocr_ui, "call_ocr", side_effect=_fake_call_ocr), \
                     mock.patch.object(ocr_ui, "find_binary_toggle", return_value={"state": "off", "on": (200, 520), "off": (240, 520)}), \
                     mock.patch.object(printjob.bsapp, "Foreground"), \
                     mock.patch.object(printjob.bsapp, "click", side_effect=_fake_click), \
                     mock.patch.object(printjob.bsapp, "key"), \
                     mock.patch.object(printjob.bsapp, "capture", side_effect=_fake_capture), \
                     mock.patch.object(printjob.bsapp, "save_shot", return_value="/tmp/s.png"), \
                     mock.patch.object(printjob.time, "sleep"):
                    return printjob.send(
                        f3mf, plate=1, mapping=[], timelapse=False, bed_leveling=False,
                        dry_run=True, pre_sliced=True, printer_name="Workshop P3C", printer_model="P3C",
                    ), dlg_state

            # 2. Dialog shows "Garage P3C", must switch to "Workshop P3C" (row y~92, NOT P3C/Garage P3C)
            res_ok, st_ok = _run_same_model_send(switch_works=True)
            self.assertTrue(res_ok["dry_run"])
            self.assertEqual(res_ok["dialog"]["printer"], "Workshop P3C")
            self.assertTrue(
                any(orig == (230, 282) and 76 <= cy <= 108 for _, cy, orig in st_ok["clicks"]),
                f"Expected click on Workshop P3C row in {st_ok['clicks']!r}",
            )

            # 3. Stalled dropdown still showing "Garage P3C" MUST fail closed with GuiError(exit_code=4)
            with self.assertRaises(bsapp.GuiError) as cm_mm:
                _run_same_model_send(switch_works=False)
            self.assertEqual(cm_mm.exception.exit_code, 4)

            # 4. Explicit OFFLINE fails closed with GuiError(exit_code=4) BEFORE opening Send dialog
            with self.assertRaises(bsapp.GuiError) as cm_off:
                _run_same_model_send(switch_works=True, explicit_offline=True)
            self.assertEqual(cm_off.exception.exit_code, 4)
            self.assertIn("offline", str(cm_off.exception).lower())

    def test_r8_p1_2_p1_3_p1_4_telemetry_bleed_symbol_bypass_and_printers_config_ssot(self):
        """P1-2/P1-3/P1-4: strict_custom & pre-serial uniqueness in gui/cloud.py, symbol/emoji fail-closed in
        printer_specs.printer_names_match, _pick_printer_row strict_custom, and platform_paths.printers_config_path()."""
        from bambu_core import platform_paths

        # P1-3: Symbol/emoji identity names MUST fail closed (never match arbitrary printers)
        self.assertFalse(printer_specs.printer_names_match(".", "P1S"))
        self.assertFalse(printer_specs.printer_names_match("---", "P1S"))
        self.assertFalse(printer_specs.printer_names_match("🔥", "P3C"))
        self.assertTrue(printer_specs.printer_names_match("🔥", "🔥"))
        self.assertTrue(printer_specs.printer_names_match("", "P3C"))
        self.assertTrue(printer_specs.printer_names_match("   ", "P3C"))
        self.assertFalse(printer_specs.printer_names_match("🔥", None))

        # P1-3: _pick_printer_row passes strict_custom=True so bare "P3C" never matches "Workshop P3C"
        rows_bare = [("P3C Idle", (10.0, 10.0, 110.0, 30.0))]
        self.assertIsNone(device._pick_printer_row(rows_bare, "Workshop P3C", expected_model="P3C"))
        self.assertIsNotNone(device._pick_printer_row(rows_bare, "P3C", expected_model="P3C"))

        # P1-2 & P1-4: gui/cloud.py isolation + platform_paths.printers_config_path() precedence
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            dir_cfg = os.path.join(td, "explicit")
            dir_state = os.path.join(td, "state")
            dir_home = os.path.join(td, "home")
            os.makedirs(dir_cfg, exist_ok=True)
            os.makedirs(dir_state, exist_ok=True)
            os.makedirs(dir_home, exist_ok=True)
            explicit_cfg = os.path.join(dir_cfg, "custom-printers.json")
            state_cfg = os.path.join(dir_state, "printers.json")
            home_cfg = os.path.join(dir_home, "printers.json")
            status_path = os.path.join(td, "cloud-status.json")

            # Precedence: BAM_PRINTERS_CONFIG -> BAM_STATE_DIR -> BAMBUILD_HOME -> ~/.bambuild
            base_env = dict(os.environ)
            for k in ("BAM_PRINTERS_CONFIG", "BAM_STATE_DIR", "BAMBUILD_HOME"):
                base_env.pop(k, None)
            with mock.patch.dict(os.environ, dict(base_env, BAM_PRINTERS_CONFIG=explicit_cfg, BAM_STATE_DIR=dir_state, BAMBUILD_HOME=dir_home), clear=True):
                self.assertEqual(platform_paths.printers_config_path(), os.path.abspath(explicit_cfg))
                self.assertEqual(gui_cloud._printers_config_path(), os.path.abspath(explicit_cfg))
            with mock.patch.dict(os.environ, dict(base_env, BAM_STATE_DIR=dir_state, BAMBUILD_HOME=dir_home), clear=True):
                self.assertEqual(platform_paths.printers_config_path(), os.path.abspath(state_cfg))
                self.assertEqual(gui_cloud._printers_config_path(), os.path.abspath(state_cfg))
            with mock.patch.dict(os.environ, dict(base_env, BAMBUILD_HOME=dir_home), clear=True):
                self.assertEqual(platform_paths.printers_config_path(), os.path.abspath(home_cfg))

            # Single default-named P3C in BAM_STATE_DIR: "Garage P3C" MUST NOT bleed "P3C" serial!
            with open(state_cfg, "w", encoding="utf-8") as fh:
                json.dump({"printers": [{"id": "p3c-1", "name": "P3C", "model": "P3C", "serial": "SER_P3C_1"}]}, fh)
            with open(status_path, "w", encoding="utf-8") as fh:
                json.dump({
                    "connected": True,
                    "device_id": "SER_P3C_1",
                    "at": now,
                    "print": {"dev_id": "SER_P3C_1", "gcode_state": "IDLE"},
                    "devices": {
                        "SER_P3C_1": {
                            "connected": True,
                            "device_id": "SER_P3C_1",
                            "at": now,
                            "print": {"dev_id": "SER_P3C_1", "gcode_state": "IDLE"},
                        }
                    },
                }, fh)
            with mock.patch.dict(os.environ, dict(base_env, BAM_STATE_DIR=dir_state, BAMBU_CLOUD_STATUS=status_path), clear=True):
                self.assertIsNone(gui_cloud._resolve_device_serial("Garage P3C", "P3C"))
                self.assertIsNone(gui_cloud.read_for_printer("Garage P3C", "P3C", now=now))
                self.assertEqual(gui_cloud._resolve_device_serial("P3C", "P3C"), "SER_P3C_1")

            # Two P3Cs where one lacks a serial in BAM_PRINTERS_CONFIG -> MUST fail closed (None)!
            with open(explicit_cfg, "w", encoding="utf-8") as fh:
                json.dump({
                    "printers": [
                        {"id": "p3c-a", "name": "Workshop P3C", "model": "P3C", "serial": "SER_P3C_1"},
                        {"id": "p3c-b", "name": "Garage P3C", "model": "P3C", "serial": ""},
                    ]
                }, fh)
            with mock.patch.dict(os.environ, dict(base_env, BAM_PRINTERS_CONFIG=explicit_cfg, BAMBU_CLOUD_STATUS=status_path), clear=True):
                self.assertIsNone(gui_cloud._resolve_device_serial(None, "P3C"))
                self.assertIsNone(gui_cloud._resolve_device_serial("P3C", "P3C"))
                self.assertIsNone(gui_cloud._resolve_device_serial("Garage P3C", "P3C"))
                self.assertEqual(gui_cloud._resolve_device_serial("Workshop P3C", "P3C"), "SER_P3C_1")

            # P1-4: status_store._fallback_token_file honors BAM_CONFIG_DIR on Windows
            win_cfg_dir = os.path.join(td, "win-cfg")
            with mock.patch.object(status_store.sys, "platform", "win32"), \
                 mock.patch.dict(os.environ, dict(base_env, BAM_CONFIG_DIR=win_cfg_dir), clear=True):
                os.environ.pop("BAMBU_CLOUD_TOKEN_FILE", None)
                os.environ.pop("BAMBU_CLOUD_TOKEN", None)
                self.assertEqual(
                    status_store._fallback_token_file(),
                    os.path.join(os.path.abspath(win_cfg_dir), "cloud-token.json"),
                )

    def test_r8_p1_7_status_store_validation_pushall_and_watch_offline_refresh_acks(self):
        """P1-7 & P2: _validate_raw_entry rejects OFFLINE & non-numeric at; consume_pushall_trigger handles
        unlink failure; watch() preserves online=False, refreshes /user/bind, and ignores FAILED acks."""
        now = time.time()
        # 1. status_store._validate_raw_entry rejects gcode_state="OFFLINE" even with inherited connected=True
        with tempfile.TemporaryDirectory() as td:
            sp = os.path.join(td, "nested", "cloud-status.json")
            os.makedirs(os.path.dirname(sp), exist_ok=True)
            doc = {
                "connected": True,
                "device_id": "SER_A",
                "at": now,
                "print": {"dev_id": "SER_A", "gcode_state": "IDLE"},
                "devices": {
                    "SER_OFF": {
                        "device_id": "SER_OFF",
                        "at": now,
                        "print": {"dev_id": "SER_OFF", "gcode_state": "OFFLINE"},
                    },
                    "SER_BAD_AT": {
                        "connected": True,
                        "device_id": "SER_BAD_AT",
                        "at": "bad",
                        "print": {"dev_id": "SER_BAD_AT", "gcode_state": "IDLE"},
                    },
                    "SER_BOOL_AT": {
                        "connected": True,
                        "device_id": "SER_BOOL_AT",
                        "at": True,
                        "print": {"dev_id": "SER_BOOL_AT", "gcode_state": "IDLE"},
                    },
                },
            }
            with open(sp, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)
            self.assertIsNone(status_store.read_raw_status_for_device("SER_OFF", path=sp, now=now))
            self.assertTrue(status_store.is_device_explicitly_offline("SER_OFF", path=sp, now=now))
            self.assertIsNone(status_store.read_raw_status_for_device("SER_BAD_AT", path=sp, now=now))
            self.assertIsNone(status_store.read_raw_status_for_device("SER_BOOL_AT", path=sp, now=now))
            self.assertFalse(status_store.is_device_explicitly_offline("SER_BAD_AT", path=sp, now=now))

            # 2. request_pushall creates missing parent dir; consume_pushall_trigger returns False when unlink fails
            fresh_sp = os.path.join(td, "brand-new-dir", "cloud-status.json")
            status_store.request_pushall(fresh_sp)
            trig = status_store.pushall_trigger_file(fresh_sp)
            self.assertTrue(os.path.isfile(trig))
            with mock.patch.object(bambu_cloud.os, "unlink", side_effect=PermissionError("sharing violation")):
                self.assertFalse(bambu_cloud.consume_pushall_trigger(100.0, 0.0, trigger_file=trig))
            self.assertTrue(os.path.isfile(trig))
            self.assertTrue(bambu_cloud.consume_pushall_trigger(100.0, 0.0, trigger_file=trig))
            self.assertFalse(os.path.exists(trig))

        # 3. Real bambu_cloud.watch() preserves online=False as OFFLINE/connected=False, refreshes /user/bind,
        # and ignores {"result": "FAILED"} command-rejection acks!
        with tempfile.TemporaryDirectory() as td:
            vcloud = vc.VirtualBambuCloud(uid="900022233", access_token="sim_watch_r8_tok", cert_dir=os.path.join(td, "certs"))
            dev_on = vcloud.add_printer(model="H2D", name="Online H2D", serial="09400R800000001", online=True)
            dev_off = vcloud.add_printer(model="P3C", name="Offline P3C", serial="33100R800000002", online=False)
            dev_on.state.gcode_state = "IDLE"
            vcloud.start()
            try:
                tok_path = vcloud.write_token_file(os.path.join(td, "cloud-token.json"))
                status_path = os.path.join(td, "cloud-status.json")
                stop_ev = threading.Event()
                env_patch = dict(
                    vcloud.env_vars(token_path=tok_path),
                    BAMBU_CLOUD_STATUS=status_path,
                    BAMBU_CLOUD_BIND_REFRESH_S="0.3",
                )
                with mock.patch.dict(os.environ, env_patch):
                    t = threading.Thread(target=bambu_cloud.watch, kwargs={"stop_event": stop_ev, "max_runtime_s": 8.0}, daemon=True)
                    t.start()
                    # Wait until initial online H2D IDLE and offline P3C OFFLINE are persisted
                    deadline = time.time() + 5.0
                    doc = None
                    while time.time() < deadline:
                        doc = status_store.read_status_json(status_path)
                        devs = (doc or {}).get("devices") or {}
                        on_st = ((devs.get(dev_on.serial) or {}).get("print") or {}).get("gcode_state")
                        off_e = devs.get(dev_off.serial) or {}
                        if on_st == "IDLE" and off_e.get("connected") is False and (off_e.get("print") or {}).get("gcode_state") == "OFFLINE":
                            break
                        time.sleep(0.1)

                    self.assertIsNotNone(doc)
                    off_entry = (doc.get("devices") or {}).get(dev_off.serial) or {}
                    self.assertFalse(off_entry.get("connected"), "online=False bound device must record connected=False")
                    self.assertEqual((off_entry.get("print") or {}).get("gcode_state"), "OFFLINE")

                    # Verify _extract_topic_serial strictly enforces parts[2] == "report"
                    self.assertEqual(bambu_cloud._extract_topic_serial(f"device/{dev_on.serial}/report"), dev_on.serial)
                    self.assertEqual(bambu_cloud._extract_topic_serial(f"device/{dev_on.serial}/request"), "")

                    # Inject a command-rejection FAILED ack on report topic -> must NOT overwrite/corrupt state!
                    vcloud.inject_raw_mqtt_delta(
                        dev_on.serial,
                        {"command": "pause", "result": "FAILED", "gcode_state": "FAILED"},
                    )
                    # Follow with a valid urgent delta so we prove watch processed past the FAILED ack
                    vcloud.inject_raw_mqtt_delta(
                        dev_on.serial,
                        {"spd_lvl": 3},
                    )
                    deadline_ack = time.time() + 4.0
                    doc_ack = None
                    while time.time() < deadline_ack:
                        doc_ack = status_store.read_status_json(status_path)
                        p_on = (((doc_ack or {}).get("devices") or {}).get(dev_on.serial) or {}).get("print") or {}
                        if p_on.get("spd_lvl") == 3:
                            break
                        time.sleep(0.08)
                    p_after_ack = (((doc_ack or {}).get("devices") or {}).get(dev_on.serial) or {}).get("print") or {}
                    self.assertEqual(p_after_ack.get("spd_lvl"), 3)
                    self.assertEqual(p_after_ack.get("gcode_state"), "IDLE", "FAILED command ack must not clobber gcode_state")
                    self.assertNotEqual(p_after_ack.get("result"), "FAILED")

                    # Add a newly bound device and silently toggle dev_on offline (broadcast=False)
                    # -> periodic /user/bind refresh MUST detect BOTH!
                    dev_new = vcloud.add_printer(model="X1C", name="New X1C", serial="00M00R800000003", online=True)
                    dev_new.state.gcode_state = "RUNNING"
                    vcloud.set_online(dev_on.serial, False, broadcast=False)

                    deadline2 = time.time() + 5.0
                    doc2 = None
                    while time.time() < deadline2:
                        doc2 = status_store.read_status_json(status_path)
                        devs2 = (doc2 or {}).get("devices") or {}
                        new_st = ((devs2.get(dev_new.serial) or {}).get("print") or {}).get("gcode_state")
                        on_now = devs2.get(dev_on.serial) or {}
                        if new_st == "RUNNING" and on_now.get("connected") is False and (on_now.get("print") or {}).get("gcode_state") == "OFFLINE":
                            break
                        time.sleep(0.1)
                    stop_ev.set()
                    t.join(timeout=4.0)

                devs2 = (doc2 or {}).get("devices") or {}
                self.assertEqual(((devs2.get(dev_new.serial) or {}).get("print") or {}).get("gcode_state"), "RUNNING")
                self.assertFalse((devs2.get(dev_on.serial) or {}).get("connected"))
                self.assertEqual(((devs2.get(dev_on.serial) or {}).get("print") or {}).get("gcode_state"), "OFFLINE")
                self.assertNotEqual(((devs2.get(dev_on.serial) or {}).get("print") or {}).get("result"), "FAILED")
            finally:
                vcloud.stop()

        # 4. P2: workspace/printers.py enriches secondary printer AMS hardware type via read_raw_status_for_device(pr_serial)
        from workspace import printers as ws_printers
        with tempfile.TemporaryDirectory() as td:
            cfg = os.path.join(td, "printers.json")
            sp = os.path.join(td, "cloud-status.json")
            with open(cfg, "w", encoding="utf-8") as fh:
                json.dump({
                    "printers": [
                        {"id": "p1", "name": "Primary P1S", "model": "P1S", "serial": "SER_PRIMARY", "gateway_url": "http://127.0.0.1:1", "printer_num": 1},
                        {"id": "p2", "name": "Secondary P3C", "model": "P3C", "serial": "SER_SECONDARY", "gateway_url": "http://127.0.0.1:1", "printer_num": 2},
                    ]
                }, fh)
            with open(sp, "w", encoding="utf-8") as fh:
                json.dump({
                    "connected": True,
                    "device_id": "SER_PRIMARY",
                    "at": now,
                    "print": {"dev_id": "SER_PRIMARY", "gcode_state": "IDLE", "ams": {"ams": [{"id": "0", "info": "1"}]}},
                    "devices": {
                        "SER_PRIMARY": {
                            "connected": True, "device_id": "SER_PRIMARY", "at": now,
                            "print": {"dev_id": "SER_PRIMARY", "gcode_state": "IDLE", "ams": {"ams": [{"id": "0", "info": "1"}]}},
                        },
                        "SER_SECONDARY": {
                            "connected": True, "device_id": "SER_SECONDARY", "at": now,
                            "print": {"dev_id": "SER_SECONDARY", "gcode_state": "IDLE", "ams": {"ams": [{"id": "0", "info": "3"}]}},
                        },
                    },
                }, fh)
            fake_http = mock.Mock()
            fake_http.request_json.return_value = (
                200,
                {
                    "connected": True, "state": "IDLE", "status_age_s": 1.0,
                    "temperatures": {}, "ams": [{"id": 0, "trays": []}],
                },
            )
            with mock.patch.dict(os.environ, {"BAMBU_CLOUD_STATUS": sp}):
                pm = ws_printers.PrinterManager(config_path=cfg, ams_cache_path=os.path.join(td, "ams.json"), http_client=fake_http)
                st_sec = pm.get_status(pm.get("p2"), include_plug=False)
            self.assertEqual(len(st_sec["ams_units"]), 1)
            # info="3" -> AMS 2 Pro (ams_type == 3) from SER_SECONDARY, NOT type 1 from SER_PRIMARY!
            self.assertEqual(st_sec["ams_units"][0]["ams_type"], 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
