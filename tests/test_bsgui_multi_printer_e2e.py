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

            connect_exe = bsapp._bundle_executable("/Applications/Bambu Connect.app")
            studio_exe = bsapp._bundle_executable("/Applications/BambuStudio.app")
            ps_both = (
                f" 101 {studio_exe}\n"
                f" 202 {clone_exe} --datadir {dd_target}\n"
                f" 303 {clone_exe} --datadir {dd_sibling}\n"
                f" 404 {connect_exe}\n"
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

            # Real Bambu Studio 2.x 2-line Printer card: "Printer ®" tooltip header above Line 1 ("Sim P3C #2(LAN)")
            # and Line 2 ("Bambu Lab P3C 0.4mm") subtitle -> must isolate Line 1 and strip (LAN) cleanly!
            words_2line = [
                ("Send print job", (80.0, 10.0, 176.0, 24.0)),
                ("Printer ®", (220.0, 172.0, 292.0, 188.0)),
                ("Sim P3C #2(LAN)", (293.8, 211.8, 410.2, 228.8)),
                ("Bambu Lab P3C 0.4mm", (290.0, 236.0, 444.0, 250.0)),
            ]
            pr_lbl2, pr_xy2 = printjob._read_send_dialog_printer_info(dlg_im, words_2line, cat_en)
            self.assertEqual(pr_lbl2, "Sim P3C #2")
            self.assertIsNotNone(pr_xy2)
            self.assertTrue(290.0 <= pr_xy2[0] <= 415.0 and 210.0 <= pr_xy2[1] <= 230.0)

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

    def test_r8_slice2_vortek_r_mapping_readback_double_click_and_popup_dismiss(self):
        """P1-5 & P2: printjob.send() with mapping=['R3'] on P3C Vortek matches bare-digit OCR readback 'A3',
        routes double-click through bsapp.double_click(), sorts popups by -layer, and dismisses stuck popups."""
        with tempfile.TemporaryDirectory() as td:
            f3mf = os.path.join(td, "vortek_part.gcode.3mf")
            _make_min_save_3mf(f3mf, plate_name="Plate 1", orca=False)

            d = object.__new__(device.Device)
            d.pid = 777
            d.wid = 888
            d.printer_name = "Workshop P3C"
            d.printer_model = "P3C"
            d._catalog = i18n.Catalog("Bambu Studio", "en", {})
            d.im = _make_studio_image()
            d.words = [("Print plate", (1730.0, 48.0, 1840.0, 72.0))]

            send_w = {"id": 900, "x": 400, "y": 150, "w": 800, "h": 620, "layer": 0, "name": "Send print job"}
            pre_pop = {"id": 901, "x": 100, "y": 100, "w": 260, "h": 260, "layer": 100, "name": "PreExisting"}
            low_pop = {"id": 902, "x": 450, "y": 300, "w": 600, "h": 360, "layer": 100, "name": "Lower"}
            top_pop = {"id": 903, "x": 450, "y": 300, "w": 600, "h": 360, "layer": 101, "name": "VortekTop"}

            ui_state = {"mapped": "A1", "popup_open": False, "dialog_open": True}
            clicks = []
            dclicks = []
            keys = []
            captured_ids = []

            def _fake_all_windows():
                wins = [
                    {"id": d.wid, "x": 0, "y": 0, "w": 1920, "h": 964, "layer": 0, "name": "vortek_part"},
                    send_w,
                    pre_pop,
                ]
                if ui_state["popup_open"]:
                    wins.extend([low_pop, top_pop])
                return wins

            def _fake_click(x, y, origin=None, settle=0.15, pid=None):
                clicks.append((x, y, origin))
                if origin == (send_w["x"], send_w["y"]) and abs(x - 120.0) < 5.0 and abs(y - 360.0) < 5.0:
                    ui_state["popup_open"] = True

            def _fake_double_click(x, y, origin=None, settle=0.15, pid=None):
                dclicks.append((x, y, origin))
                # Commit slot 3 on double-click, deliberately keep popup open to exercise escape dismissal!
                ui_state["mapped"] = "A3"

            def _fake_key(name_or_code, cmd=False):
                keys.append(name_or_code)
                if name_or_code == "escape":
                    if ui_state["popup_open"]:
                        ui_state["popup_open"] = False
                    else:
                        ui_state["dialog_open"] = False

            def _fake_capture(wid):
                captured_ids.append(wid)
                return Image.new("RGB", (600, 360), (40, 40, 42))

            def _fake_read_send_dialog(w, catalog=None):
                return {
                    "job": "vortek_part_Plate 1",
                    "time": "10m",
                    "weight_g": 12.5,
                    "printer": "Workshop P3C",
                    "printer_xy": (180.0, 210.0),
                    "mapping": [ui_state["mapped"]],
                    "mapping_bare": [True],
                    "chip_xy": [(120.0, 360.0)],
                    "toggle_xy": {
                        "timelapse": {"on": (240.0, 480.0), "off": (280.0, 480.0)},
                        "bed_leveling": {"on": (540.0, 480.0), "off": (580.0, 480.0)},
                    },
                    "timelapse": "off",
                    "bed_leveling": "on",
                }

            d.show_device_tab = lambda **kw: d
            d.verify_selected_printer = lambda *a, **kw: "Workshop P3C"
            d.all_windows = _fake_all_windows
            d.find = lambda pat: {"x": 1785.0, "y": 60.0, "box": (1730, 48, 1840, 72)}
            d.dialog = lambda name, timeout=5.0: send_w if ui_state["dialog_open"] else None

            with mock.patch.object(printjob.device, "Device", return_value=d), \
                 mock.patch.object(printjob.cloud, "is_printer_explicitly_offline", return_value=False), \
                 mock.patch.object(printjob.cloud, "read_for_printer", return_value={"state": "IDLE", "subtask_name": ""}), \
                 mock.patch.object(printjob, "open_file", return_value={"opened": f3mf}), \
                 mock.patch.object(printjob, "_print_plate_enabled", return_value=True), \
                 mock.patch.object(printjob, "read_send_dialog", side_effect=_fake_read_send_dialog), \
                 mock.patch.object(printjob, "_find_popup_slot_in_image", return_value=(225.0, 232.0)), \
                 mock.patch.object(printjob.bsapp, "Foreground"), \
                 mock.patch.object(printjob.bsapp, "capture", side_effect=_fake_capture), \
                 mock.patch.object(printjob.bsapp, "click", side_effect=_fake_click), \
                 mock.patch.object(printjob.bsapp, "double_click", side_effect=_fake_double_click), \
                 mock.patch.object(printjob.bsapp, "key", side_effect=_fake_key), \
                 mock.patch.object(printjob.time, "sleep"):
                res = printjob.send(
                    f3mf,
                    mapping=["R3"],
                    dry_run=True,
                    plate=1,
                    pre_sliced=True,
                    printer_name="Workshop P3C",
                    printer_model="P3C",
                )

            self.assertTrue(res["dry_run"])
            self.assertEqual(res["dialog"]["mapping"], ["A3"])
            # Must pick newly-opened highest-layer popup (id=903, layer=101), ignoring pre-existing 901 & lower 902
            self.assertIn(903, captured_ids)
            self.assertNotIn(901, captured_ids)
            self.assertNotIn(902, captured_ids)
            # Must have routed double-click through bsapp.double_click and dismissed stuck popup with escape
            self.assertEqual(len(dclicks), 1)
            self.assertEqual(dclicks[0], (225.0, 232.0, (top_pop["x"], top_pop["y"])))
            self.assertGreaterEqual(keys.count("escape"), 2)
            # Sanity: on non-Vortek printer or explicit prefixed A3 on coexisting Vortek, R3 MUST NOT match A3
            self.assertFalse(printjob._slot_labels_match("R3", "A3", vortek=False, observed_bare=True))
            self.assertFalse(printjob._slot_labels_match("R3", "A3", vortek=True, observed_bare=False))
            self.assertTrue(printjob._slot_labels_match("R3", "A3", vortek=True, observed_bare=True))
            self.assertTrue(printjob._slot_labels_match("A3", "A3", vortek=True, observed_bare=False))
            self.assertTrue(printjob._slot_labels_match("R3", "R3", vortek=True, observed_bare=False))

    def test_r8_1_vortek_coexisting_explicit_a1_does_not_match_r1_while_bare_1_matches(self):
        """R8-1: On a coexisting H3C (regular AMS + Vortek rack), explicit prefixed 'A1' (mapping_bare=[False])
        MUST NOT match requested mapping=['R1'] (fails closed), while bare digit '1' (mapping_bare=[True]) DOES."""
        with tempfile.TemporaryDirectory() as td:
            f3mf = os.path.join(td, "h3c_coexist.gcode.3mf")
            _make_min_save_3mf(f3mf, plate_name="Plate 1", orca=False)
            dlg_im = Image.new("RGB", (700, 692), (34, 36, 40))

            def _run_h3c_with_chip(chip_word):
                dlg_win = {"id": 501, "x": 100, "y": 50, "w": 700, "h": 692, "layer": 0}
                pop_win = {"id": 502, "x": 140, "y": 300, "w": 420, "h": 260, "layer": 101}
                st_ui = {"popup_open": False, "dialog_open": True, "popup_opened": False}

                d = object.__new__(device.Device)
                d.pid = 777
                d.wid = 888
                d.printer_name = "Lab H3C"
                d.printer_model = "H3C"
                d._catalog = i18n.Catalog("Bambu Studio", "en", {})
                d.im = _make_studio_image()
                d.words = [("Print plate", (1730.0, 48.0, 1840.0, 72.0))]
                d.show_device_tab = lambda **kw: d
                d.verify_selected_printer = lambda *a, **kw: "Lab H3C"
                d.find = lambda pat: {"x": 1785.0, "y": 60.0, "box": (1730, 48, 1840, 72)}
                d.dialog = lambda name, timeout=5.0: dlg_win if st_ui["dialog_open"] else None
                d.all_windows = lambda: ([dlg_win, pop_win] if st_ui["popup_open"] else [dlg_win])

                def _fake_ocr_window(_wid, **_kw):
                    return (
                        dlg_im,
                        [
                            ("Send print job", (20.0, 12.0, 180.0, 32.0)),
                            ("h3c_coexist.gcode_Plate 1", (220.0, 95.0, 480.0, 115.0)),
                            ("Printer", (30.0, 210.0, 95.0, 230.0)),
                            ("Lab H3C", (130.0, 208.0, 240.0, 232.0)),
                        ],
                    )

                def _fake_ocr_crop(_im, region, **_kw):
                    # Filament strip region returns the single chip word (either explicit "A1" or bare "1")
                    if region[1] >= dlg_im.height * 0.45:
                        return [(chip_word, (110.0, 390.0, 138.0, 412.0))]
                    return []

                def _fake_click(x, y, origin=None, **_kw):
                    if origin == (dlg_win["x"], dlg_win["y"]) and 100 <= x <= 150 and 380 <= y <= 425:
                        st_ui["popup_open"] = True
                        st_ui["popup_opened"] = True
                    elif origin == (pop_win["x"], pop_win["y"]):
                        st_ui["popup_open"] = False

                def _fake_key(name, **_kw):
                    if name == "escape":
                        if st_ui["popup_open"]:
                            st_ui["popup_open"] = False
                        else:
                            st_ui["dialog_open"] = False

                with mock.patch.object(printjob.device, "Device", return_value=d), \
                     mock.patch.object(printjob.cloud, "is_printer_explicitly_offline", return_value=False), \
                     mock.patch.object(printjob.cloud, "read_for_printer", return_value={"state": "IDLE", "subtask_name": ""}), \
                     mock.patch.object(printjob, "open_file", return_value={"opened": f3mf}), \
                     mock.patch.object(printjob, "_print_plate_enabled", return_value=True), \
                     mock.patch.object(printjob, "_ocr_window", side_effect=_fake_ocr_window), \
                     mock.patch.object(ocr_ui, "ocr_crop", side_effect=_fake_ocr_crop), \
                     mock.patch.object(ocr_ui, "find_binary_toggle", return_value={"state": "off", "on": (200, 520), "off": (240, 520)}), \
                     mock.patch.object(printjob, "_find_popup_slot_in_image", return_value=(200.0, 120.0)), \
                     mock.patch.object(printjob.bsapp, "Foreground"), \
                     mock.patch.object(printjob.bsapp, "capture", return_value=dlg_im), \
                     mock.patch.object(printjob.bsapp, "click", side_effect=_fake_click), \
                     mock.patch.object(printjob.bsapp, "double_click"), \
                     mock.patch.object(printjob.bsapp, "key", side_effect=_fake_key), \
                     mock.patch.object(printjob.bsapp, "save_shot", return_value="/tmp/s.png"), \
                     mock.patch.object(printjob.time, "sleep"):
                    return printjob.send(
                        f3mf, plate=1, mapping=["R1"], timelapse=False, bed_leveling=False,
                        dry_run=True, pre_sliced=True, printer_name="Lab H3C", printer_model="H3C",
                    ), st_ui

            # 1. Explicit prefixed "A1" on coexisting H3C MUST NOT match "R1": tries to switch, and fails closed!
            with self.assertRaises(bsapp.GuiError) as cm_exp:
                _run_h3c_with_chip("A1")
            self.assertEqual(cm_exp.exception.exit_code, 6)
            self.assertIn("mapping", str(cm_exp.exception).lower())

            # 2. Bare Vortek digit "1" normalized to "A1" with mapping_bare=[True] DOES match "R1" without popup!
            res_bare, st_bare = _run_h3c_with_chip("1")
            self.assertTrue(res_bare["dry_run"])
            self.assertEqual(res_bare["dialog"]["mapping"], ["A1"])
            self.assertEqual(res_bare["dialog"]["mapping_bare"], [True])
            self.assertFalse(st_bare["popup_opened"])

    def test_r8_2_send_dialog_preserves_custom_parenthesized_qualifier_and_fails_closed(self):
        """R8-2: Custom parenthesized qualifiers like 'Workshop P3C (West)' are NEVER stripped as status suffixes,
        while known status suffixes like '(Idle)' / '(Offline)' ARE stripped; targeting 'Workshop P3C' fails closed."""
        cat_en = i18n.studio("en")
        dlg_im = Image.new("RGB", (700, 692), (34, 36, 40))

        # 1. Direct preservation & status-only stripping checks
        for raw, expected in (
            ("Workshop P3C (West) ▾", "Workshop P3C (West)"),
            ("Workshop P3C (West) (Idle) v", "Workshop P3C (West)"),
            ("Workshop P3C (West) (Offline)", "Workshop P3C (West)"),
            ("Workshop P3C (West) Idle ▾", "Workshop P3C (West)"),
            ("Workshop P3C (West)(LAN)", "Workshop P3C (West)"),
            ("Sim P3C #2(LAN)", "Sim P3C #2"),
            ("Sim H2D #3 (LAN) (Idle)", "Sim H2D #3"),
            ("Workshop P3C (Idle) ▾", "Workshop P3C"),
            ("Bambu Lab P3C (Online)", "Bambu Lab P3C"),
        ):
            words = [
                ("Send print job", (20.0, 12.0, 180.0, 32.0)),
                ("Printer", (30.0, 210.0, 95.0, 230.0)),
                (raw, (130.0, 208.0, 340.0, 232.0)),
            ]
            got, _ = printjob._read_send_dialog_printer_info(dlg_im, words, cat_en)
            self.assertEqual(got, expected, f"raw={raw!r}")

        # 1b. Dynamic multi-language status & (LAN) stripping across EVERY installed Bambu Studio locale
        for lang in i18n.studio_available_languages():
            cat_l = i18n.studio(lang=lang)
            for key in ("(LAN)", "Idle", "Offline", "Online", "Printing", "Busy"):
                for variant in cat_l.variants(key):
                    if not variant:
                        continue
                    v = variant.strip()
                    cand = f"Workshop P3C (West){v}" if v.startswith(("(", "（", "[", "【")) else f"Workshop P3C (West) {v}"
                    self.assertEqual(
                        device._strip_row_status(cand, cat=cat_l),
                        "Workshop P3C (West)",
                        f"lang={lang} key={key} variant={v!r} cand={cand!r}",
                    )
                    self.assertTrue(
                        device._printer_row_matches("Workshop P3C (West)", cand, expected_model="P3C", strict_custom=True),
                        f"lang={lang} key={key} variant={v!r}",
                    )
        # Fallback non-English rows work even on CI without BambuStudio.app installed
        for raw_row in (
            "Sim P3C #2（局域网）",
            "Sim P3C #2（區域網）",
            "Sim P3C #2 Fuera de línea",
            "Sim P3C #2 Hors ligne",
            "Sim P3C #2 Не в сети",
            "Sim P3C #2 オフライン",
            "Sim P3C #2 Boşta",
        ):
            self.assertEqual(device._strip_row_status(raw_row), "Sim P3C #2", raw_row)

        # 2. Send dialog showing "Workshop P3C (West)" MUST fail closed (exit 4) when caller targets "Workshop P3C"
        with tempfile.TemporaryDirectory() as td:
            f3mf = os.path.join(td, "west_part.gcode.3mf")
            _make_min_save_3mf(f3mf, plate_name="Plate 1", orca=False)
            dlg_win = {"id": 601, "x": 100, "y": 50, "w": 700, "h": 692, "layer": 0}
            fake_dev = mock.MagicMock()
            fake_dev.pid = 111
            fake_dev.wid = 222
            fake_dev.im = dlg_im
            fake_dev.words = [("Total time: 10m", (500, 90, 640, 110))]
            fake_dev._cat.return_value = cat_en
            fake_dev.find.return_value = {"x": 500, "y": 50, "box": (460, 35, 540, 65)}
            fake_dev.dialog.side_effect = [dlg_win, None]
            fake_dev.all_windows.return_value = []

            def _fake_ocr_window(_w, **_kw):
                return (
                    dlg_im,
                    [
                        ("Send print job", (20.0, 12.0, 180.0, 32.0)),
                        ("west_part.gcode_Plate 1", (220.0, 95.0, 480.0, 115.0)),
                        ("Printer", (30.0, 210.0, 95.0, 230.0)),
                        ("Workshop P3C (West) (Idle) ▾", (130.0, 208.0, 360.0, 232.0)),
                    ],
                )

            with mock.patch.object(printjob.device, "Device", return_value=fake_dev), \
                 mock.patch.object(printjob.cloud, "is_printer_explicitly_offline", return_value=False), \
                 mock.patch.object(printjob.cloud, "read_for_printer", return_value=None), \
                 mock.patch.object(printjob, "open_file", return_value={"opened": f3mf}), \
                 mock.patch.object(printjob, "_print_plate_enabled", return_value=True), \
                 mock.patch.object(printjob, "_ocr_window", side_effect=_fake_ocr_window), \
                 mock.patch.object(printjob, "_read_filament_chips", return_value=[]), \
                 mock.patch.object(ocr_ui, "ocr_crop", return_value=[]), \
                 mock.patch.object(ocr_ui, "find_binary_toggle", return_value={"state": "off", "on": (200, 520), "off": (240, 520)}), \
                 mock.patch.object(printjob.bsapp, "Foreground"), \
                 mock.patch.object(printjob.bsapp, "click"), \
                 mock.patch.object(printjob.bsapp, "key"), \
                 mock.patch.object(printjob.bsapp, "capture", return_value=dlg_im), \
                 mock.patch.object(printjob.bsapp, "save_shot", return_value="/tmp/s.png"), \
                 mock.patch.object(printjob.time, "sleep"):
                with self.assertRaises(bsapp.GuiError) as cm_west:
                    printjob.send(
                        f3mf, plate=1, mapping=[], timelapse=False, bed_leveling=False,
                        dry_run=True, pre_sliced=True, printer_name="Workshop P3C", printer_model="P3C",
                    )
            self.assertEqual(cm_west.exception.exit_code, 4)
            self.assertIn("Workshop P3C (West)", str(cm_west.exception))

    def test_r8_4_watch_queued_idle_report_cannot_overwrite_bind_offline(self):
        """R8-4: A stale queued IDLE MQTT report MUST NOT overwrite a bind-derived OFFLINE / connected=False state;
        only /user/bind online=True (or an explicit active state) clears bind_offline_serials."""
        with tempfile.TemporaryDirectory() as td:
            vcloud = vc.VirtualBambuCloud(uid="900033344", access_token="sim_watch_r84_tok", cert_dir=os.path.join(td, "certs"))
            dev_on = vcloud.add_printer(model="H2D", name="Online H2D", serial="09400R840000001", online=True)
            dev_off = vcloud.add_printer(model="P3C", name="Offline P3C", serial="33100R840000002", online=False)
            dev_on.state.gcode_state = "IDLE"
            dev_off.state.gcode_state = "IDLE"
            vcloud.start()
            try:
                tok_path = vcloud.write_token_file(os.path.join(td, "cloud-token.json"))
                status_path = os.path.join(td, "cloud-status.json")
                stop_ev = threading.Event()
                env_patch = dict(
                    vcloud.env_vars(token_path=tok_path),
                    BAMBU_CLOUD_STATUS=status_path,
                    BAMBU_CLOUD_BIND_REFRESH_S="0.4",
                )
                with mock.patch.dict(os.environ, env_patch):
                    t = threading.Thread(target=bambu_cloud.watch, kwargs={"stop_event": stop_ev, "max_runtime_s": 8.0}, daemon=True)
                    t.start()
                    # Wait for initial sync (dev_on IDLE, dev_off OFFLINE)
                    deadline = time.time() + 5.0
                    while time.time() < deadline:
                        doc = status_store.read_status_json(status_path)
                        devs = (doc or {}).get("devices") or {}
                        on_st = ((devs.get(dev_on.serial) or {}).get("print") or {}).get("gcode_state")
                        off_e = devs.get(dev_off.serial) or {}
                        if on_st == "IDLE" and off_e.get("connected") is False and (off_e.get("print") or {}).get("gcode_state") == "OFFLINE":
                            break
                        time.sleep(0.08)

                    # Inject a stale queued IDLE report for offline dev_off, followed by a sentinel delta on dev_on
                    vcloud.inject_raw_mqtt_delta(dev_off.serial, {"command": "push_status", "gcode_state": "IDLE"})
                    vcloud.inject_raw_mqtt_delta(dev_on.serial, {"spd_lvl": 4})

                    deadline_sent = time.time() + 4.0
                    doc_after = None
                    while time.time() < deadline_sent:
                        doc_after = status_store.read_status_json(status_path)
                        p_on = (((doc_after or {}).get("devices") or {}).get(dev_on.serial) or {}).get("print") or {}
                        if p_on.get("spd_lvl") == 4:
                            break
                        time.sleep(0.08)

                    off_after = ((doc_after or {}).get("devices") or {}).get(dev_off.serial) or {}
                    self.assertFalse(off_after.get("connected"), "Queued IDLE must NOT flip bind-offline device to connected=True")
                    self.assertEqual((off_after.get("print") or {}).get("gcode_state"), "OFFLINE")

                    # Now bring dev_off back online via /user/bind -> next bind refresh clears offline and restores IDLE!
                    vcloud.set_online(dev_off.serial, True, broadcast=False)
                    deadline_rec = time.time() + 5.0
                    doc_rec = None
                    while time.time() < deadline_rec:
                        doc_rec = status_store.read_status_json(status_path)
                        off_rec = ((doc_rec or {}).get("devices") or {}).get(dev_off.serial) or {}
                        if off_rec.get("connected") is True and (off_rec.get("print") or {}).get("gcode_state") == "IDLE":
                            break
                        time.sleep(0.08)

                    stop_ev.set()
                    t.join(timeout=4.0)

                off_final = ((doc_rec or {}).get("devices") or {}).get(dev_off.serial) or {}
                self.assertTrue(off_final.get("connected"))
                self.assertEqual((off_final.get("print") or {}).get("gcode_state"), "IDLE")
            finally:
                vcloud.stop()

    def test_r8_slice2_device_multi_ams_vortek_ht_select_load_unload(self):
        """P2: device.py _select_slot / load / unload work with string labels ('B2', 'R5', 'HT1'),
        7/9-slot Vortek racks, and cloud tray_now encodings without TypeError or IndexError."""
        def _make_dev(slots_list, cloud_seq):
            d = object.__new__(device.Device)
            d.pid = 555
            d.wid = 666
            d._catalog = i18n.Catalog("Bambu Studio", "en", {})
            d.im = _make_studio_image()
            d.words = []
            d.show_device_tab = lambda **kw: d
            d.refresh = lambda: d
            d.read_ams = lambda: {"humidity_pct": 20, "slots": [dict(s) for s in slots_list]}
            d.icon_state = lambda g=None: "idle"
            d.geom = lambda: {"nozzle_region": (10, 10, 90, 30)}
            d.need = lambda pat, what=None: {"x": 50.0, "y": 50.0, "box": (40, 40, 60, 60), "text": pat}
            d.text = lambda reg: "30 / %d" % d._st["nozzle_t"]
            d._st = {"nozzle_t": 0, "load_en": True, "unload_en": True, "cloud_idx": 0}
            d._button_enabled = lambda lbl: d._st["load_en"] if lbl == "Load" else d._st["unload_en"]

            def _cloud_read():
                idx = min(d._st["cloud_idx"], len(cloud_seq) - 1)
                return dict(cloud_seq[idx])

            d._cloud_read = _cloud_read

            def _wait_both(screen_pred, cloud_pred, timeout, every=1.5, use_cloud=None):
                d._st["cloud_idx"] += 1
                c_now = d._cloud_read()
                d._st["nozzle_t"] = c_now.get("nozzle_target", 0)
                if d._st["nozzle_t"] == 0:
                    d._st["load_en"] = False
                    d._st["unload_en"] = False
                return bool(screen_pred()), bool(cloud_pred(c_now)), c_now

            d._wait_both = _wait_both
            return d

        # 1. Mixed multi-AMS + Vortek 9-slot + AMS-HT slots: load("B2"), load("R5"), load("HT1")
        mixed_slots = (
            [{"id": i, "slot": f"A{i+1}", "exists": True, "xy": (100 + i * 50, 400)} for i in range(4)]
            + [{"id": 4 + i, "slot": f"B{i+1}", "exists": True, "xy": (100 + i * 50, 470)} for i in range(4)]
            + [{"id": 8 + i, "slot": f"R{i+1}", "exists": True, "xy": (100 + i * 50, 540)} for i in range(9)]
            + [{"id": 17, "slot": "HT1", "exists": True, "xy": (600, 470)}]
        )
        for label, target_tray_now in (("B2", 5), ("R5", (32 << 8) | 4), ("HT1", 128)):
            with self.subTest(load_slot=label, tray_now=target_tray_now):
                cloud_seq = [
                    {"state": "IDLE", "nozzle_target": 0, "tray_now": None, "ams_trays": {"A1": {}, "B2": {}, "R5": {}, "HT1": {}}},
                    {"state": "IDLE", "nozzle_target": 250, "tray_now": None, "ams_trays": {"A1": {}, "B2": {}, "R5": {}, "HT1": {}}},
                    {"state": "IDLE", "nozzle_target": 0, "tray_now": target_tray_now, "ams_trays": {"A1": {}, "B2": {}, "R5": {}, "HT1": {}}},
                ]
                d = _make_dev(mixed_slots, cloud_seq)
                clicked = []
                with mock.patch.object(device.bsapp, "Foreground"), \
                     mock.patch.object(device.bsapp, "click", side_effect=lambda x, y, **kw: clicked.append((x, y))), \
                     mock.patch.object(device.time, "sleep"):
                    r = d.load(label)
                self.assertTrue(r["changed"])
                self.assertTrue(r["loaded"])
                self.assertEqual(r["slot"], label)
                self.assertTrue(r["cloud_verified"])
                expected_entry = next(s for s in mixed_slots if s["slot"] == label)
                self.assertEqual(clicked[0], (expected_entry["xy"][0], expected_entry["xy"][1] - 20))

        # 2. Standalone 7-slot P3C rack: unload(slot=None) iterates past slot 3 (e.g. slot 6 = A7) and resolves tray_now=128 (HT1)
        p3c_slots = [
            {"id": i, "slot": f"A{i+1}", "exists": True, "xy": (100 + i * 50, 400)} for i in range(7)
        ] + [{"id": 7, "slot": "HT1", "exists": True, "xy": (500, 470)}]
        cloud_unload_ht = [
            {"state": "IDLE", "nozzle_target": 0, "tray_now": 128, "ams_trays": {"HT1": {}}},
            {"state": "IDLE", "nozzle_target": 250, "tray_now": 128, "ams_trays": {"HT1": {}}},
            {"state": "IDLE", "nozzle_target": 0, "tray_now": None, "ams_trays": {"HT1": {}}},
        ]
        d_ht = _make_dev(p3c_slots, cloud_unload_ht)
        ht_clicks = []
        with mock.patch.object(device.bsapp, "Foreground"), \
             mock.patch.object(device.bsapp, "click", side_effect=lambda x, y, **kw: ht_clicks.append((x, y))), \
             mock.patch.object(device.time, "sleep"):
            r_un = d_ht.unload(slot=None)
        self.assertTrue(r_un["changed"])
        self.assertEqual(r_un["slot"], "HT1")
        self.assertEqual(ht_clicks[0], (500, 450), "tray_now=128 must select HT1 directly, not index slots[128]")

        # Unload(slot=None) without cloud iterates all 7 slots and finds slot A7 (index 6)
        d_7 = _make_dev(p3c_slots[:7], [])
        d_7._cloud_read = lambda: None
        selected_order = []
        orig_sel = device.Device._select_slot

        def _track_select(sl):
            entry = orig_sel(d_7, sl)
            selected_order.append(entry["slot"])
            return entry

        d_7._select_slot = _track_select
        d_7._button_enabled = lambda lbl: bool(selected_order and selected_order[-1] == "A7" and lbl == "Unload")
        with mock.patch.object(device.bsapp, "Foreground"), \
             mock.patch.object(device.bsapp, "click"), \
             mock.patch.object(device.time, "sleep"):
            r_dry = d_7.unload(slot=None, dry_run=True)
        self.assertTrue(r_dry["dry_run"])
        self.assertEqual(r_dry["slot"], "A7")
        self.assertEqual(selected_order, ["A1", "A2", "A3", "A4", "A5", "A6", "A7"])

    def test_r8_slice2_server_dry_error_popover_cleanup_and_connect_escape(self):
        """P2: server._run_action cleans popovers on dry=True error when frame is None, skips when frame is set;
        bsapp.double_click checks _covered_by(); bambu_connect presses escape when dropdown picked is None."""
        # 1. gui/server.py dry=True error cleanup (real Studio vs static frame fixture)
        with mock.patch.object(bsapp, "ensure_unlocked", return_value=True), \
             mock.patch.object(bsapp, "app_pid", return_value=4242), \
             mock.patch.object(device.Device, "__init__", side_effect=bsapp.GuiError("boom", exit_code=3)), \
             mock.patch.object(device.Device, "close_popovers", return_value="escaped") as m_close:
            code1, res1 = gui_server._run_action("light", {"on": True}, dry=True)
            self.assertEqual(code1, 3)
            self.assertFalse(res1["ok"])
            self.assertEqual(res1.get("popover_cleanup"), "escaped")
            m_close.assert_called_once_with(opener=None)

            m_close.reset_mock()
            code2, res2 = gui_server._run_action("light", {"on": True, "frame": "0,25,1280,800"}, dry=True)
            self.assertEqual(code2, 3)
            self.assertFalse(res2["ok"])
            self.assertNotIn("popover_cleanup", res2)
            m_close.assert_not_called()

        # 2. bsapp.double_click runs _covered_by() check and posts click_state 1 then 2
        mouse_events = []
        fake_quartz = mock.Mock(kCGEventLeftMouseDown=1, kCGEventLeftMouseUp=2)
        with mock.patch.object(bsapp, "Quartz", fake_quartz), \
             mock.patch.object(bsapp, "target_frame", return_value=(100, 50, 1920, 964)), \
             mock.patch.object(bsapp, "app_pid", return_value=4242), \
             mock.patch.object(bsapp, "_covered_by", return_value=None) as m_cov, \
             mock.patch.object(bsapp, "_hover"), \
             mock.patch.object(bsapp, "_mouse", side_effect=lambda k, x, y, click_state=1: mouse_events.append((k, x, y, click_state))), \
             mock.patch.object(bsapp.time, "sleep"):
            bsapp.double_click(20, 30, origin=(100, 50), settle=0.0)
        m_cov.assert_called_once_with(4242, 120, 80)
        self.assertEqual([e[3] for e in mouse_events], [1, 1, 2, 2])
        self.assertTrue(all((e[1], e[2]) == (120, 80) for e in mouse_events))

        # 3. bambu_connect.send sends escape before clicking cancel_xy when printer dropdown picked is None
        with tempfile.TemporaryDirectory() as td:
            orca_3mf = os.path.join(td, "orca_mismatch.gcode.3mf")
            _make_min_save_3mf(orca_3mf, plate_name="Plate 1", orca=True)
            fake_im = Image.new("RGB", (1280, 800), (24, 26, 30))
            events = []
            fake_state = {
                "modal_box": (200, 150, 1080, 620),
                "printer": "Bambu Labs P1S",
                "printer_xy": (320.0, 240.0),
                "mapping": ["A1"],
                "chip_xy": [(280.0, 340.0)],
                "toggle_xy": {"timelapse": {"on": (400, 480), "off": (450, 480)}, "bed_leveling": {"on": (800, 480), "off": (850, 480)}},
                "timelapse": "off",
                "bed_leveling": "on",
                "cancel_xy": (860.0, 590.0),
                "send_xy": (960.0, 590.0),
            }
            ui_stage = {"step": "import"}

            def _fake_connect_click(x, y, **kw):
                events.append(("click", x, y))
                if ui_stage["step"] == "import":
                    ui_stage["step"] = "preview"
                elif ui_stage["step"] == "preview":
                    ui_stage["step"] = "modal"

            def _fake_connect_ocr(im, languages=None):
                if ui_stage["step"] == "import":
                    return [
                        ("Import file", (350.0, 220.0, 480.0, 245.0)),
                        ("Import Gcode 3MF", (620.0, 420.0, 780.0, 450.0)),
                    ]
                if ui_stage["step"] == "preview":
                    return [
                        ("Print", (1080.0, 120.0, 1160.0, 150.0)),
                        ("Bed type: Textured PEI", (900.0, 220.0, 1150.0, 245.0)),
                    ]
                return [
                    ("Send to print", (240.0, 180.0, 380.0, 205.0)),
                    ("Send", (920.0, 575.0, 990.0, 605.0)),
                ]

            with mock.patch.object(bambu_connect, "is_available", return_value=True), \
                 mock.patch.object(bambu_connect, "_dismiss_stale_modals"), \
                 mock.patch.object(bambu_connect.bsapp, "ensure_running", return_value=1234), \
                 mock.patch.object(bambu_connect.bsapp, "check_frame", return_value=5678), \
                 mock.patch.object(bambu_connect.bsapp, "capture", return_value=fake_im), \
                 mock.patch.object(bambu_connect.bsapp, "save_shot", return_value=os.path.join(td, "shot.png")), \
                 mock.patch.object(bambu_connect.bsapp, "Foreground"), \
                 mock.patch.object(bambu_connect.bsapp, "click", side_effect=_fake_connect_click), \
                 mock.patch.object(bambu_connect.bsapp, "key", side_effect=lambda k, **kw: events.append(("key", k))), \
                 mock.patch.object(bambu_connect.subprocess, "run"), \
                 mock.patch.object(bambu_connect.screen_status, "ocr", side_effect=_fake_connect_ocr), \
                 mock.patch.object(bambu_connect.ocr_ui, "ocr_crop", return_value=[]), \
                 mock.patch.object(bambu_connect, "read_send_modal", return_value=fake_state), \
                 mock.patch.object(bambu_connect.cloud, "is_printer_explicitly_offline", return_value=False), \
                 mock.patch.object(bambu_connect.cloud, "read_for_printer", return_value={"state": "IDLE", "subtask_name": ""}), \
                 mock.patch.object(bambu_connect.time, "sleep"):
                with self.assertRaises(bsapp.GuiError) as ctx:
                    bambu_connect.send(orca_3mf, dry_run=True, printer_name="Workshop P3C", printer_model="P3C")
            self.assertEqual(ctx.exception.exit_code, 4)
            self.assertIn(("key", "escape"), events)
            self.assertIn(("click", 860.0, 590.0), events)
            self.assertLess(events.index(("key", "escape")), events.index(("click", 860.0, 590.0)))

    def test_chaos_hardening_scroll_popup_cjk_send_disabled_and_focus_recovery(self):
        """Regression tests for all 6 real-Studio chaos hardening fixes (Linux/Windows/macOS portable):
        1. _find_printer_in_popup scrolls down & up across overflowing 14-printer lists and stops at bounds.
        2. CJK sidebar prefix '〉Sim P1S #1' strips cleanly; Send dialog Chinese '打印机 ②' + detached 'C' refresh icon.
        3. _send_button_enabled distinguishes green enabled vs gray disabled Send button.
        4. dismiss_popover works off-Device tab (no Control header).
        5. _perform_click re-activates pid when a non-system app steals focus while sliding past Notification Center.
        6. open_studio_file detects non-isolated single_instance=False extra PID spawn cleanly."""
        # 1. Scrollable printer popup (below-the-fold target found on scroll step 2)
        pop = {"id": 901, "x": 20, "y": 110, "w": 216, "h": 364, "layer": 101}
        pop_im = Image.new("RGB", (216, 364), (255, 255, 255))
        pages = [
            [
                ("My Device", (16, 12, 120, 28)),
                ("Sim A1 #4(LAN)", (36, 48, 160, 64)),
                ("Sim H2D #3(LAN)", (36, 84, 160, 100)),
                ("Sim P1S #1(LAN)", (36, 120, 160, 136)),
                ("Sim P2S #10(LAN)", (36, 156, 160, 172)),
            ],
            [
                ("Sim P3C #2(LAN)", (36, 48, 160, 64)),
                ("Sim X1C #6(LAN)", (36, 84, 160, 100)),
                ("Sim X1E #7(LAN)", (36, 120, 160, 136)),
                ("Sim X2D #14(LAN)", (36, 156, 160, 172)),
            ],
        ]
        scroll_deltas = []
        page_idx = {"i": 0}
        fake_q = mock.Mock(
            kCGScrollEventUnitLine=0,
            kCGHIDEventTap=0,
            CGEventCreateScrollWheelEvent=lambda _src, _unit, _cnt, delta: scroll_deltas.append(delta) or mock.Mock(),
            CGEventSetLocation=mock.Mock(),
            CGEventPost=mock.Mock(),
        )
        def _fake_scroll_ocr(_im, **_kw):
            return pages[min(page_idx["i"], len(pages) - 1)]
        def _adv_scroll(_src, _unit, _cnt, delta):
            scroll_deltas.append(delta)
            if delta < 0:
                page_idx["i"] = min(len(pages) - 1, page_idx["i"] + 1)
            return mock.Mock()
        fake_q.CGEventCreateScrollWheelEvent = _adv_scroll
        from gui import printer_picker
        with mock.patch.object(printer_picker, "Quartz", fake_q), \
             mock.patch.object(printer_picker.bsapp, "capture", return_value=pop_im), \
             mock.patch.object(printer_picker.bsapp, "_hover"), \
             mock.patch.object(printer_picker.ocr_ui, "call_ocr", side_effect=_fake_scroll_ocr), \
             mock.patch.object(printer_picker.time, "sleep"):
            hit, _, _ = printer_picker._find_printer_in_popup(pop, "Sim X2D #14", expected_model="X2D", vlangs=("en-US",))
        self.assertIsNotNone(hit)
        self.assertTrue(len(scroll_deltas) >= 1 and scroll_deltas[0] < 0)

        # 2. CJK sidebar prefix & Chinese Send dialog ('打印机 ②' + detached far-right 'C' refresh icon)
        self.assertEqual(device._strip_sidebar_printer_prefix("〉Sim P1S #1"), "Sim P1S #1")
        cat_zh = i18n.Catalog("Bambu Studio", "zh_CN", {"Printer": "打印机", "Send print job": "发送打印任务", "Send": "发送"})
        dlg_im = Image.new("RGB", (700, 692), (245, 245, 245))
        zh_words = [
            ("发送打印任务", (78.0, 9.9, 162.0, 26.1)),
            ("打印机 ②", (220.0, 178.0, 286.0, 194.0)),
            ("Sim P3C #2（LAN）", (294.0, 218.0, 410.0, 232.0)),
            ("Bambu Lab P3C 0.4mm", (294.0, 242.0, 444.0, 254.0)),
            ("C", (528.0, 228.0, 544.0, 244.0)),
        ]
        pr_zh, _ = printjob._read_send_dialog_printer_info(dlg_im, zh_words, cat_zh)
        self.assertEqual(pr_zh, "Sim P3C #2")

        # 3. _send_button_enabled distinguishes enabled green button vs disabled gray button
        cat_en = i18n.Catalog("Bambu Studio", "en", {})
        send_words = [("Send", (610.0, 640.0, 654.0, 656.0))]
        gray_im = Image.new("RGB", (700, 692), (190, 190, 190))
        self.assertIs(printjob._send_button_enabled(gray_im, send_words, cat_en), False)
        green_im = Image.new("RGB", (700, 692), (245, 245, 245))
        for y in range(632, 666):
            for x in range(592, 672):
                green_im.putpixel((x, y), (0, 174, 66))
        self.assertIs(printjob._send_button_enabled(green_im, send_words, cat_en), True)

        # 4. dismiss_popover off-Device tab (no Control header) clicks neutral chrome instead of raising
        dev = object.__new__(device.Device)
        dev.im = Image.new("RGB", (1920, 964), (245, 245, 245))
        dev.words = [("Preview", (212.0, 41.0, 293.0, 58.0))]
        dev._cat = lambda: cat_en
        clicked_pts = []
        with mock.patch.object(device.bsapp, "click", side_effect=lambda x, y, **kw: clicked_pts.append((x, y))), \
             mock.patch.object(device.time, "sleep"):
            dev.dismiss_popover()
        self.assertEqual(len(clicked_pts), 1)
        self.assertEqual(clicked_pts[0][1], 16.0)

        # 5. _perform_click re-activates pid if a non-system app steals focus while sliding past Notification Center
        reactivated = []
        cov_seq = iter([
            (99, "Notification Center"),   # initial hover under Notification Center (persistent skips wait loop)
            (77, "Bambu Connect"),         # after sliding left, Bambu Connect stole focus!
            None,                          # after re-activate(pid), clear!
        ])
        clicked_at = []
        with mock.patch.object(bsapp, "_hover"), \
             mock.patch.object(bsapp, "_covered_by", side_effect=lambda *_a: next(cov_seq, None)), \
             mock.patch.object(bsapp, "_ax_window_at", return_value=(mock.Mock(), (0, 25, 1920, 964))), \
             mock.patch.object(bsapp, "_offsets", return_value=[(-360, 0)]), \
             mock.patch.object(bsapp, "_ax_move"), \
             mock.patch.object(bsapp, "_ax_frame", return_value=(-360, 25, 1920, 964)), \
             mock.patch.object(bsapp, "activate", side_effect=lambda p, timeout=1.5: reactivated.append(p) or True), \
             mock.patch.object(bsapp, "_last_cover", {"Notification Center": time.time()}), \
             mock.patch.object(bsapp.time, "sleep"):
            bsapp._perform_click(1860, 80, lambda x, y, s: clicked_at.append((x, y)), origin=(0, 25), settle=0.0, pid=4242)
        self.assertEqual(reactivated, [4242])
        self.assertEqual(clicked_at, [(1500, 105)])

        # 6. open_studio_file detects non-isolated single_instance=False extra PID spawn cleanly
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BSGUI_PID", None)
            os.environ.pop("BSGUI_DATADIR", None)
            pid_seq = iter([[100], [100, 200]])
            with mock.patch.object(bsapp, "_all_bundle_pids", side_effect=lambda *_a: next(pid_seq)), \
                 mock.patch.object(bsapp.subprocess, "run", return_value=mock.Mock(returncode=0)):
                with self.assertRaises(bsapp.GuiError) as octx:
                    bsapp.open_studio_file(100, "/tmp/demo.gcode.3mf", app_path="/Applications/BambuStudio.app")
            self.assertIn("single_instance", str(octx.exception))

    def test_r9_slice3_p3c_vortek_device_geom_downloading_and_ams(self):
        """R9 Slice 3 (P0-7, P0-8, P1-8): Device.geom() clamps progress bar strictly left of
        Control header, dynamically locates P3C Lamp/Nozzle/Bed below Unclamped row, Device.read()
        classifies Downloading...(87%) as PREPARE with subtask_name preserved, and Device.read_ams()
        reads P3C Vortek R1..R7 slots without Auto-refill."""
        # Cross-platform unit checks (synthetic + _pair)
        self.assertEqual(device.Device._pair("22 /0"), (22, 0))
        self.assertEqual(device.Device._pair("25 -"), (25, 0))
        self.assertEqual(device.Device._pair("25 /_"), (25, 0))
        self.assertTrue(ocr_ui.slot_labels_match("R3", "A3", vortek=True, observed_bare=True))
        self.assertFalse(ocr_ui.slot_labels_match("R3", "A3", vortek=True, observed_bare=False))

        # Synthetic P3C layout check (works on Linux/Windows without macOS Vision)
        from PIL import Image, ImageDraw
        syn = Image.new("RGB", (1920, 963), (41, 41, 41))
        draw = ImageDraw.Draw(syn)
        # Draw white progress bar from x=390..1150 at y=850 and bright Vortek rack graphic at x=1360..1450
        draw.rectangle((390, 845, 1150, 855), fill=(210, 210, 210))
        draw.rectangle((1360, 820, 1450, 880), fill=(230, 230, 230))
        dev = object.__new__(device.Device)
        dev.im = syn
        dev._cat = lambda: i18n.Catalog("Bambu Studio", "en", {})
        dev.words = [
            ("Control", (1325.0, 89.0, 1376.0, 103.0)),
            ("Unclamped", (1358.0, 152.0, 1428.0, 166.0)),
            ("22 /0", (1350.0, 212.0, 1403.0, 226.0)),
            ("°C", (1425.0, 212.0, 1442.0, 226.0)),
            ("25 -", (1350.0, 274.0, 1403.0, 288.0)),
            ("°C", (1425.0, 274.0, 1442.0, 288.0)),
            ("100%", (1339.0, 410.0, 1381.0, 424.0)),
            ("Lamp", (1409.0, 411.0, 1451.0, 425.0)),  # +322px below Control (P3C offset!)
            ("Printing Progress", (245.0, 742.0, 355.0, 759.0)),
            ("Plate 1.gcode_Fluted Dispenser", (380.0, 795.0, 690.0, 811.0)),
            ("Downloading...(87%)", (380.0, 862.0, 495.0, 878.0)),
        ]
        g = dev.geom()
        # Control left is 1325 -> progress_region & bar_end MUST stay strictly left of Control panel
        self.assertLess(g["progress_region"][2], 1325.0 - 20.0)
        self.assertLess(g["pause"][0], 1325.0)
        # Nozzle/Bed targets MUST land on P3C's 219 / 281 rows (NOT P1S's 156 / 212)
        self.assertAlmostEqual(g["nozzle_target"][1], 219.0, delta=6.0)
        self.assertAlmostEqual(g["bed_target"][1], 281.0, delta=6.0)
        with mock.patch.object(dev, "read_ams", return_value={"humidity_pct": 31, "slots": []}):
            r = dev.read()
        self.assertEqual(r["state"], "PREPARE")
        self.assertEqual(r["subtask_name"], "Plate 1.gcode_Fluted Dispenser")
        self.assertEqual(r["progress"], 87)
        self.assertEqual(r["temperatures"]["nozzle"], 22)
        self.assertEqual(r["temperatures"]["bed"], 25)

        # Real P3C Vortek screenshot test (when macOS Vision OCR is available)
        p3c_fixture = os.path.join(os.path.dirname(__file__), "screens", "p3c-vortek-downloading.png")
        if sys.platform == "darwin" and os.path.isfile(p3c_fixture):
            im = Image.open(p3c_fixture)
            d_real = object.__new__(device.Device)
            d_real.im = im
            d_real.words = ocr_ui.call_ocr(im, scale=2)
            d_real._cat = lambda: i18n.Catalog("Bambu Studio", "en", {})
            ctl = d_real.control_header()
            g_real = d_real.geom()
            self.assertIsNotNone(ctl)
            self.assertLess(g_real["progress_region"][2], ctl["box"][0] - 20.0)
            r_real = d_real.read()
            self.assertEqual(r_real["state"], "PREPARE")
            self.assertIn("Fluted Dispenser", r_real["subtask_name"])
            self.assertEqual(r_real["progress"], 87)
            self.assertEqual(r_real["temperatures"]["nozzle"], 22)
            self.assertEqual(r_real["temperatures"]["bed"], 25)
            self.assertEqual(r_real["ams"]["humidity_pct"], 31)
            slots = r_real["ams"]["slots"]
            self.assertEqual([s["slot"] for s in slots], [f"R{i}" for i in range(1, 8)])
            self.assertEqual([s["exists"] for s in slots], [True, True, True, True, True, False, False])

    def test_r9_slice3_printjob_disabled_send_aborts_printer_model_and_localized_confirm(self):
        """R9 Slice 3 (Kills M5 + P1-4 + P2-1):
        1. printjob.send(dry_run=False) aborts fail-closed (exit_code=4) when send_enabled is False.
        2. printjob.send(pre_sliced=False, printer_model='P3C') forwards printer_model to slicer.slice_file.
        3. printjob.confirm_sent() detects non-English upload errors via i18n.upload_error_re().
        4. printjob.send(dry_run=False) rejects a printer in PREPARE/Downloading as busy."""
        from PIL import Image
        cat_en = i18n.Catalog("Bambu Studio", "en", {})

        with tempfile.TemporaryDirectory() as td:
            f3mf = os.path.join(td, "part.3mf")
            with open(f3mf, "wb") as fh:
                fh.write(b"PK\x05\x06" + b"\x00" * 18)

            # 1 & 2. Fake Device + disabled Send button (dry_run=False) -> MUST abort exit_code=4,
            # AND slicer.slice_file MUST have received printer_model="P3C"!
            slice_calls = []
            clicked = []

            class _FakeDev:
                pid = 1234
                wid = 5678
                im = Image.new("RGB", (1920, 964), (40, 40, 40))
                words = []
                def _cat(self): return cat_en
                def show_device_tab(self, **_kw): return self
                def verify_selected_printer(self, *_a, **_kw): return "P3C"
                def icon_state(self, *_a): return "idle"
                def read(self): return {"state": "IDLE", "subtask_name": "", "layer_num": 0, "total_layers": 0}
                def find(self, *_a, **_kw): return {"x": 1800.0, "y": 80.0, "box": (1750, 70, 1850, 90)}
                def dialog(self, *_a, **_kw): return {"id": 999, "x": 400, "y": 100, "w": 700, "h": 692}
                def all_windows(self): return []
                def _find_in_window(self, *_a, **_kw):
                    raise AssertionError("MUST NOT look up or click Send when send_enabled is False!")

            fake_state = {
                "job": "part", "time": "1h0m", "printer": "P3C", "printer_xy": (350, 225),
                "mapping": ["R1"], "mapping_bare": [True], "chip_xy": [(100, 380)],
                "toggle_xy": {"timelapse": {"on": (1, 1), "off": (2, 2)}, "bed_leveling": {"on": (3, 3), "off": (4, 4)}},
                "timelapse": "off", "bed_leveling": "on", "send_enabled": False, "error_banner": None,
            }

            def _fake_slice(path, **kw):
                slice_calls.append(kw)
                return {"file": path, "plate": 1, "plate_name": "Plate 1", "layers": 10,
                        "estimated_time": "10m", "filaments": [], "warnings": [], "temp_dir": None}

            with mock.patch.object(printjob.device, "Device", return_value=_FakeDev()), \
                 mock.patch.object(printjob.cloud, "is_printer_explicitly_offline", return_value=False), \
                 mock.patch.object(printjob.cloud, "read_for_printer", return_value=None), \
                 mock.patch.object(printjob.slicer, "plate_names", return_value={1: "Plate 1"}), \
                 mock.patch.object(printjob.slicer, "is_min_save", return_value=False), \
                 mock.patch.object(printjob.slicer, "slice_file", side_effect=_fake_slice), \
                 mock.patch.object(printjob, "open_file", return_value={"opened": True}), \
                 mock.patch.object(printjob, "_print_plate_enabled", return_value=True), \
                 mock.patch.object(printjob, "read_send_dialog", return_value=fake_state), \
                 mock.patch.object(printjob.bsapp, "Foreground"), \
                 mock.patch.object(printjob.bsapp, "click", side_effect=lambda *a, **k: clicked.append(a)), \
                 mock.patch.object(printjob.bsapp, "key"), \
                 mock.patch.object(printjob.bsapp, "capture", return_value=Image.new("RGB", (700, 692), (40, 40, 40))), \
                 mock.patch.object(printjob.bsapp, "save_shot", return_value="/tmp/send-disabled.png"), \
                 mock.patch.object(printjob.time, "sleep"):
                with self.assertRaises(bsapp.GuiError) as ctx:
                    printjob.send(f3mf, dry_run=False, printer_name="P3C", printer_model="P3C")
            self.assertEqual(ctx.exception.exit_code, 4)
            self.assertIn("disabled", str(ctx.exception).lower())
            self.assertEqual(len(slice_calls), 1)
            self.assertEqual(slice_calls[0].get("printer_model"), "P3C")

            # 3. confirm_sent() detects localized Chinese upload error via i18n.upload_error_re()
            class _FakeConfirmDev(_FakeDev):
                def _cat(self): return i18n.Catalog("Bambu Studio", "zh_CN", {"Send print job": "发送打印任务"})
            with mock.patch.object(printjob.bsapp, "capture", return_value=Image.new("RGB", (700, 692), (40, 40, 40))), \
                 mock.patch.object(printjob.ocr_ui, "call_ocr", return_value=[("上传失败，请检查网络", (100, 100, 300, 120))]), \
                 mock.patch.object(printjob.time, "sleep"):
                with self.assertRaises(bsapp.GuiError) as cctx:
                    printjob.confirm_sent(_FakeConfirmDev(), {"id": 999}, f3mf, 1, "Plate 1", None, timeout=5)
            self.assertEqual(cctx.exception.exit_code, 6)

            # 4. Pre-send busy check rejects a printer currently Downloading... (PREPARE) even when icon_state=="idle"
            class _BusyPrepDev(_FakeDev):
                def read(self): return {"state": "PREPARE", "subtask_name": "other.gcode", "layer_num": 0, "total_layers": 0}
            with mock.patch.object(printjob.device, "Device", return_value=_BusyPrepDev()), \
                 mock.patch.object(printjob.cloud, "is_printer_explicitly_offline", return_value=False), \
                 mock.patch.object(printjob.cloud, "read_for_printer", return_value=None):
                with self.assertRaises(bsapp.GuiError) as bctx:
                    printjob.send(f3mf, dry_run=False, printer_name="P3C", printer_model="P3C")
            self.assertEqual(bctx.exception.exit_code, 4)
            self.assertIn("busy", str(bctx.exception).lower())

    def test_r9_slice2_p3c_send_dialog_trimode_calibration_preserves_auto(self):
        """R9 Slice 2 (P0-2): Send dialog parser reads all 3 tri-mode [Auto|On|Off] calibration
        toggles on real P3C screenshot, and printjob.send(calib=...) preserves 'auto' instead of
        clobbering Studio's Auto Bed Leveling to On."""
        from PIL import Image

        # 1. Real P3C Send dialog fixture check (macOS Vision OCR)
        p3c_send = os.path.join(os.path.dirname(__file__), "screens", "p3c-send-dialog.png")
        if sys.platform == "darwin" and os.path.isfile(p3c_send):
            im = Image.open(p3c_send)
            words = ocr_ui.call_ocr(im, scale=2)
            st = printjob._parse_send_dialog_image(im, words, catalog=i18n.Catalog("Bambu Studio", "en", {}))
            self.assertEqual(st["printer"], "P3C")
            self.assertEqual(st["timelapse"], "off")
            self.assertEqual(st["bed_leveling"], "on")
            self.assertEqual(st["flow_calibration"], "auto")
            self.assertEqual(st["nozzle_offset_calibration"], "auto")
            for k in ("bed_leveling", "flow_calibration", "nozzle_offset_calibration"):
                self.assertIn("auto", st["toggle_xy"][k])
                self.assertIn("on", st["toggle_xy"][k])
                self.assertIn("off", st["toggle_xy"][k])

        # 2. Cross-platform printjob.send(dry_run=True, calib=...) clicks 'auto' (NOT 'on') and toggles flow/offset
        cat_en = i18n.Catalog("Bambu Studio", "en", {})
        with tempfile.TemporaryDirectory() as td:
            f3mf = os.path.join(td, "part.gcode.3mf")
            with open(f3mf, "wb") as fh:
                fh.write(b"PK\x05\x06" + b"\x00" * 18)

            cur = {
                "job": "part_Plate 1", "time": "1h0m", "printer": "P3C", "printer_xy": (350, 225),
                "mapping": ["A5"], "mapping_bare": [True], "chip_xy": [(100, 380)],
                "toggle_xy": {
                    "timelapse": {"on": (275, 531), "off": (320, 531)},
                    "bed_leveling": {"auto": (571, 531), "on": (615, 531), "off": (659, 531)},
                    "flow_calibration": {"auto": (231, 565), "on": (276, 564), "off": (319, 564)},
                    "nozzle_offset_calibration": {"auto": (571, 565), "on": (616, 564), "off": (658, 564)},
                    "first_layer_inspect": None,
                },
                "timelapse": "off", "bed_leveling": "on", "flow_calibration": "auto",
                "nozzle_offset_calibration": "auto", "first_layer_inspect": None,
                "send_enabled": True, "error_banner": None,
            }
            clicks = []

            def _click(x, y, **_kw):
                clicks.append((x, y))
                for opt, m in cur["toggle_xy"].items():
                    if not m:
                        continue
                    for choice, xy in m.items():
                        if xy == (x, y):
                            cur[opt] = choice

            class _FakeDev:
                pid = 1234
                wid = 5678
                im = Image.new("RGB", (1920, 964), (40, 40, 40))
                words = []
                def _cat(self): return cat_en
                def show_device_tab(self, **_kw): return self
                def verify_selected_printer(self, *_a, **_kw): return "P3C"
                def find(self, *_a, **_kw): return {"x": 1800.0, "y": 80.0, "box": (1750, 70, 1850, 90)}
                def dialog(self, *_a, **_kw):
                    # After escape in dry_run, return None
                    return None if getattr(self, "_closed", False) else {"id": 999, "x": 0, "y": 0, "w": 700, "h": 692}
                def all_windows(self): return []

            fdev = _FakeDev()
            with mock.patch.object(printjob.device, "Device", return_value=fdev), \
                 mock.patch.object(printjob.cloud, "is_printer_explicitly_offline", return_value=False), \
                 mock.patch.object(printjob.cloud, "read_for_printer", return_value=None), \
                 mock.patch.object(printjob.slicer, "plate_names", return_value={1: "Plate 1"}), \
                 mock.patch.object(printjob.slicer, "is_min_save", return_value=True), \
                 mock.patch.object(printjob.slicer, "sliced_plates", return_value={1: 10}), \
                 mock.patch.object(printjob, "open_file", return_value={"opened": True}), \
                 mock.patch.object(printjob, "_print_plate_enabled", return_value=True), \
                 mock.patch.object(printjob, "read_send_dialog", side_effect=lambda *_a, **_kw: dict(cur)), \
                 mock.patch.object(printjob.bsapp, "Foreground"), \
                 mock.patch.object(printjob.bsapp, "click", side_effect=_click), \
                 mock.patch.object(printjob.bsapp, "key", side_effect=lambda *_a: setattr(fdev, "_closed", True)), \
                 mock.patch.object(printjob.bsapp, "capture", return_value=Image.new("RGB", (700, 692), (40, 40, 40))), \
                 mock.patch.object(printjob.time, "sleep"):
                res = printjob.send(
                    f3mf, dry_run=True, pre_sliced=True, plate=1,
                    printer_name="P3C", printer_model="P3C",
                    calib={
                        "bed_leveling_mode": "auto",
                        "flow_calibration_mode": "on",
                        "nozzle_offset_calibration_mode": "off",
                    },
                )
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["dialog"]["bed_leveling"], "auto")
            self.assertEqual(res["dialog"]["flow_calibration"], "on")
            self.assertEqual(res["dialog"]["nozzle_offset_calibration"], "off")
            self.assertIn((571, 531), clicks)  # clicked Auto Bed Leveling -> Auto
            self.assertIn((276, 564), clicks)  # clicked Flow Dynamics -> On
            self.assertIn((658, 564), clicks)  # clicked Nozzle Offset -> Off

    def test_find_binary_toggle_retries_crop_when_auto_missing_from_full_words(self):
        """Fix 2: find_binary_toggle(allow_auto=True) must retry ocr_crop when full words only has On/Off."""
        im = Image.new("RGB", (700, 692), (40, 40, 40))
        # Paint green highlight over the Auto pill at (571, 531)
        for dx in range(-12, 13):
            for dy in range(-6, 7):
                im.putpixel((571 + dx, 531 + dy), (0, 174, 66))
        full_words = [
            ("Auto Bed Leveling", (390.0, 523.0, 520.0, 539.0)),
            ("On", (608.0, 523.0, 628.0, 539.0)),
            ("Off", (646.0, 523.0, 670.0, 539.0)),
        ]
        crop_calls = []

        def _fake_crop(_im, _reg, scale=1, **_kw):
            crop_calls.append(scale)
            return [
                ("Auto", (555.0, 523.0, 587.0, 539.0)),
                ("On", (608.0, 523.0, 628.0, 539.0)),
                ("Off", (646.0, 523.0, 670.0, 539.0)),
            ]

        with mock.patch.object(ocr_ui, "ocr_crop", side_effect=_fake_crop):
            res = ocr_ui.find_binary_toggle(
                im, full_words, r"Auto Bed Leveling", region=(0, 500, 700, 600), allow_auto=True,
            )
        self.assertIsNotNone(res)
        self.assertTrue(crop_calls, "expected ocr_crop retry when Auto was absent in full words")
        self.assertIn("auto", res)
        self.assertEqual(res["state"], "auto")

    def test_device_read_does_not_misclassify_job_titles_as_prepare(self):
        """Fix 3: Job titles containing Downloaded/Preparation/upload never misclassify FINISH/IDLE as PREPARE."""
        im = Image.new("RGB", (1400, 900), (35, 35, 35))
        fake_geom = {
            "nozzle_region": (1000, 100, 1100, 130),
            "bed_region": (1000, 150, 1100, 180),
            "progress_region": (200, 650, 700, 820),
            "speed_region": (1000, 200, 1100, 230),
        }

        def _run_read(prog_words):
            dev = device.Device.__new__(device.Device)
            dev.im = im
            dev.words = list(prog_words)
            dev._printer_model = "P3C"
            dev._printer_name = "Lab P3C"
            dev._lang = "en"
            dev.printer_offline = lambda: False
            dev.geom = lambda: fake_geom
            dev._read_temp_pair = lambda _reg: (25, 0)
            dev.icon_state = lambda _g: "idle"
            dev.lamp_on = lambda _g: False
            dev.read_ams = lambda: {"humidity_pct": None, "slots": []}
            return dev.read()

        # 1) Finished job named "Downloaded_bracket" at 42/42 -> FINISH
        r1 = _run_read([
            ("Downloaded_bracket", (220.0, 680.0, 420.0, 700.0)),
            ("Layer: 42/42", (220.0, 730.0, 340.0, 750.0)),
        ])
        self.assertEqual(r1["state"], "FINISH")

        # 2) Finished job named "Preparation_jig" at 42/42 -> FINISH
        r2 = _run_read([
            ("Preparation_jig", (220.0, 680.0, 420.0, 700.0)),
            ("Layer: 42/42", (220.0, 730.0, 340.0, 750.0)),
        ])
        self.assertEqual(r2["state"], "FINISH")

        # 3) Idle N/A job named "upload_test" with no status text -> IDLE
        r3 = _run_read([
            ("upload_test", (220.0, 680.0, 360.0, 700.0)),
            ("Layer: N/A", (220.0, 730.0, 340.0, 750.0)),
        ])
        self.assertEqual(r3["state"], "IDLE")


if __name__ == "__main__":
    unittest.main(verbosity=2)
