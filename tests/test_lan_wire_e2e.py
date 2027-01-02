"""End-to-end wire-protocol, camera (:6000 TLS JPEG & :322 RTSPS), firmware validation, and chaos tests.

Exercises BamBuild's real direct Bambu LAN stack (`cloud/lan_printer.py`, `cloud/camera.py`,
`workspace/printers.py`) against `sim/virtual_printer.py` strictly over authentic wire protocols
(TLS MQTT, implicit FTPS, :6000 TLS JPEG, :322 RTSPS via real ffmpeg) with ZERO mock HTTP shortcuts.
"""
import asyncio
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import shutil
import sys
import time
import zipfile

from cloud import bambu_cloud
from cloud import camera as cloud_camera
from cloud import lan_printer as cloud_lan
from sim import virtual_printer as vp
from workspace import printers


def _load_sim_farm():
    repo = pathlib.Path(__file__).resolve().parent.parent
    loader = importlib.machinery.SourceFileLoader("sim_farm", str(repo / "bin" / "sim-farm"))
    spec = importlib.util.spec_from_loader("sim_farm", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _make_gcode_3mf(path, gcode_text, plate_num=1, bbox_objects=None):
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"Metadata/plate_{plate_num}.gcode", gcode_text)
        if bbox_objects is not None:
            zf.writestr(f"Metadata/plate_{plate_num}.json", json.dumps({"bbox_objects": bbox_objects}))


def test_direct_lan_printer_manager_e2e_h2d_and_h3c(tmp_path):
    """PrinterManager drives H2D (dual-nozzle + AMS-HT) & H3C (9-slot rack) purely over TLS MQTT + implicit FTPS."""
    good_3mf = tmp_path / "benchy_plate.gcode.3mf"
    _make_gcode_3mf(
        good_3mf,
        "; total layer number: 42\n"
        "; total estimated time: 1h 15m 20s\n"
        "M140 S65\nM104 S220\nM141 S50\n"
        "G1 X100 Y100 Z0.2 E1.0\nG1 X150 Y150 Z12.4 E5.0\n",
        plate_num=1,
        bbox_objects=[{"bbox": [90.0, 90.0, 160.0, 160.0]}],
    )

    st_h2d = vp.VirtualPrinterState(model="H2D", ams_preset="ams_2pro_ht", access_code="44556677", strict_ftps=True)
    st_h3c = vp.VirtualPrinterState(model="H3C", ams_preset="ams_3h", access_code="88990011", strict_ftps=True)
    _, crt1, key1 = vp.ensure_sim_certs(tmp_path / "certs", st_h2d.serial)
    _, crt2, key2 = vp.ensure_sim_certs(tmp_path / "certs", st_h3c.serial)

    async def _exercise():
        p_h2d = vp.VirtualBambuPrinter(
            st_h2d, crt1, key1, bind_ip="127.0.0.1",
            mqtt_port=0, bind_plain_port=None, bind_tls_port=None, ftps_port=0,
            enable_ssdp=False, upload_dir=tmp_path / "up_h2d",
        )
        p_h3c = vp.VirtualBambuPrinter(
            st_h3c, crt2, key2, bind_ip="127.0.0.1",
            mqtt_port=0, bind_plain_port=None, bind_tls_port=None, ftps_port=0,
            enable_ssdp=False, upload_dir=tmp_path / "up_h3c",
        )
        await p_h2d.start()
        await p_h3c.start()

        cfg_path = tmp_path / "printers.json"
        cfg_path.write_text(json.dumps({"printers": [
            {
                "id": "lab-h2d", "name": "Lab H2D", "model": "H2D",
                "ip": "127.0.0.1", "serial": st_h2d.serial, "access_code": "44556677",
                "mqtt_port": p_h2d.actual_ports["mqtt"], "ftps_port": p_h2d.actual_ports["ftps"],
            },
            {
                "id": "lab-h3c", "name": "Lab H3C", "model": "H3C",
                "ip": "127.0.0.1", "serial": st_h3c.serial, "access_code": "88990011",
                "mqtt_port": p_h3c.actual_ports["mqtt"], "ftps_port": p_h3c.actual_ports["ftps"],
            },
        ]}), encoding="utf-8")

        loaded = printers.load_printers(str(cfg_path))
        assert loaded[0]["gateway_url"] == "" and loaded[0]["bsgui_url"] == ""
        assert loaded[1]["gateway_url"] == "" and loaded[1]["bsgui_url"] == ""

        pm = printers.PrinterManager(printers=loaded, ams_cache_path=str(tmp_path / "ams_cache.json"))
        try:
            pr_h2d = pm.get("lab-h2d")
            pr_h3c = pm.get("lab-h3c")

            # 1. Live telemetry over TLS MQTT (H2D: AMS 2 Pro + 2x HT, dual-nozzle, chamber heater)
            s_h2d = await asyncio.to_thread(pm.get_status, pr_h2d, True, {})
            assert s_h2d["connected"] is True and s_h2d["state"] == "IDLE"
            assert len(s_h2d["ams_units"]) == 3
            assert s_h2d["temperatures"]["nozzle_right"] is not None
            assert s_h2d["temperatures"]["chamber_target"] is not None
            slots_h2d = {t["slot"] for t in s_h2d["trays"]}
            assert {"A1", "A4", "HT1", "HT2"}.issubset(slots_h2d)

            # H3C: 9-slot AMS 3H rack (+ EXT external spool)
            s_h3c = await asyncio.to_thread(pm.get_status, pr_h3c, True, {})
            h3c_ams = [t for t in s_h3c["trays"] if t["slot"] != "EXT"]
            assert s_h3c["connected"] is True and len(h3c_ams) == 9
            assert {t["slot"] for t in h3c_ams} == {f"A{i}" for i in range(1, 10)}

            # 2. Control commands over TLS MQTT: light, bed/nozzle/right-nozzle/chamber temps, speed, AMS edit
            await asyncio.to_thread(pm.set_light, pr_h2d, False)
            assert (await asyncio.to_thread(pm.get_status, pr_h2d, True, {}))["chamber_light"] is False
            await asyncio.to_thread(pm.set_light, pr_h2d, True)
            assert (await asyncio.to_thread(pm.get_status, pr_h2d, True, {}))["chamber_light"] is True

            await asyncio.to_thread(pm.set_bed_temp, pr_h2d, 65)
            await asyncio.to_thread(pm.set_nozzle_temp, pr_h2d, 220, "left")
            await asyncio.to_thread(pm.set_nozzle_temp, pr_h2d, 215, "right")
            await asyncio.to_thread(pm.set_chamber_temp, pr_h2d, 50)
            await asyncio.to_thread(pm.set_speed, pr_h2d, 3)

            s_after = await asyncio.to_thread(pm.get_status, pr_h2d, True, {})
            assert s_after["temperatures"]["bed_target"] == 65.0
            assert s_after["temperatures"]["nozzle_target"] == 220.0
            assert s_after["temperatures"]["nozzle_right_target"] == 215.0
            assert s_after["temperatures"]["chamber_target"] == 50.0
            assert s_after["speed_level"] == 3 and s_after["speed_pct"] == 124

            ams_r = await asyncio.to_thread(pm.ams_set_best_effort, pr_h2d, "HT1", "112233", "Bambu", "Bambu PETG HF")
            assert ams_r["ok"] is True
            s_ams = await asyncio.to_thread(pm.get_status, pr_h2d, True, {})
            ht1 = next(t for t in s_ams["trays"] if t["slot"] == "HT1")
            assert ht1["color_hex"].upper() == "#112233" and ht1["material"] == "PETG"

            # Preheat hold is a clean no-op in direct LAN mode (no gateway queue)
            assert await asyncio.to_thread(pm.create_preheat_hold, pr_h2d, str(good_3mf), ["A1"]) is None

            # 3. Full print lifecycle: implicit FTPS upload + MQTT project_file -> real 42 layers -> pause/resume/stop
            cal_opts = {
                "bed_leveling_mode": "auto",
                "flow_calibration_mode": "on",
                "motor_noise_cali": True,
                "first_layer_inspect": True,
            }
            dry = await asyncio.to_thread(
                pm.send_print, pr_h2d, str(good_3mf), 1, ["A1", "HT1"], True, False, None, True, True,
                calib=cal_opts,
            )
            assert dry["ok"] is True and dry["dry_run"] is True and dry["sent"] is False
            assert dry["calib"]["flow_cali"] is True and dry["calib"]["layer_inspect"] is True

            sent = await asyncio.to_thread(
                pm.send_print, pr_h2d, str(good_3mf), 1, ["A1", "HT1"], True, False, calib=cal_opts,
            )
            assert sent["ok"] is True and sent["sent"] is True and sent["layers"] == 42
            assert (tmp_path / "up_h2d" / "benchy_plate.gcode.3mf").is_file()
            # Wire contract: calibration prefs MUST reach the printer over MQTT (never hardcoded False!)
            assert st_h2d.last_project_file["bed_leveling"] is True
            assert st_h2d.last_project_file["flow_cali"] is True
            assert st_h2d.last_project_file["vibration_cali"] is True
            assert st_h2d.last_project_file["layer_inspect"] is True

            # Wait briefly for printer state to enter PREPARE/RUNNING, then exercise pause -> resume -> stop
            await asyncio.sleep(0.15)
            st_run = await asyncio.to_thread(pm.get_status, pr_h2d, True, {})
            assert st_run["state"] in ("PREPARE", "RUNNING") and st_run["total_layers"] == 42

            await asyncio.to_thread(pm.control_print, pr_h2d, "pause")
            assert (await asyncio.to_thread(pm.get_status, pr_h2d, True, {}))["state"] == "PAUSE"
            await asyncio.to_thread(pm.control_print, pr_h2d, "resume")
            assert (await asyncio.to_thread(pm.get_status, pr_h2d, True, {}))["state"] == "RUNNING"
            await asyncio.to_thread(pm.control_print, pr_h2d, "stop")
            assert (await asyncio.to_thread(pm.get_status, pr_h2d, True, {}))["state"] == "IDLE"
        finally:
            pm.close()
            st_h2d.stop_print_simulation()
            st_h3c.stop_print_simulation()
            await p_h2d.stop()
            await p_h3c.stop()

    asyncio.run(_exercise())


def test_firmware_rejects_invalid_3mf_over_real_ftps_mqtt(tmp_path):
    """Virtual A1 mini rejects over-temp, unsupported chamber, out-of-bounds, empty-slot, and corrupt 3MFs."""
    st = vp.VirtualPrinterState(model="A1_MINI", ams_preset="ams_lite", access_code="11223344", strict_ftps=True)
    _, crt, key = vp.ensure_sim_certs(tmp_path / "certs", st.serial)

    bad_bed = tmp_path / "hot_bed.gcode.3mf"
    _make_gcode_3mf(bad_bed, "M140 S100\nM104 S210\nG1 X50 Y50 Z0.2 E1.0\n")

    bad_chm = tmp_path / "bad_chamber.gcode.3mf"
    _make_gcode_3mf(bad_chm, "M140 S60\nM141 S55\nG1 X50 Y50 Z0.2 E1.0\n")

    bad_oob = tmp_path / "oob.gcode.3mf"
    _make_gcode_3mf(bad_oob, "M140 S60\nM104 S210\nG1 X220 Y120 Z0.2 E1.0\n")

    good_small = tmp_path / "good_small.gcode.3mf"
    _make_gcode_3mf(good_small, "; total layer number: 12\nM140 S60\nM104 S210\nG1 X90 Y90 Z10.0 E1.0\n")

    corrupt = tmp_path / "corrupt.gcode.3mf"
    corrupt.write_bytes(b"NOT-A-ZIP-ARCHIVE")

    async def _exercise():
        printer = vp.VirtualBambuPrinter(
            st, crt, key, bind_ip="127.0.0.1",
            mqtt_port=0, bind_plain_port=None, bind_tls_port=None, ftps_port=0,
            enable_ssdp=False, upload_dir=tmp_path / "uploads",
        )
        await printer.start()
        pr_cfg = {
            "id": "desk-a1m", "name": "Desk A1 mini", "model": "A1_MINI",
            "ip": "127.0.0.1", "serial": st.serial, "access_code": "11223344",
            "mqtt_port": printer.actual_ports["mqtt"], "ftps_port": printer.actual_ports["ftps"],
            "gateway_url": "", "bsgui_url": "",
        }
        pm = printers.PrinterManager(printers=[pr_cfg], ams_cache_path=str(tmp_path / "ams.json"))
        try:
            assert (await asyncio.to_thread(pm.get_status, pr_cfg, True))["connected"] is True

            for fpath, slots, expect_substr in (
                (bad_bed, ["A1"], "max 80C"),
                (bad_chm, ["A1"], "Chamber temp"),
                (bad_oob, ["A1"], "outside A1_MINI bed"),
                (good_small, ["B4"], "empty or not installed"),
                (corrupt, ["A1"], "Corrupt or invalid 3MF"),
            ):
                raised = None
                try:
                    await asyncio.to_thread(pm.send_print, pr_cfg, str(fpath), 1, slots, True, False)
                except printers.AdapterError as e:
                    raised = str(e)
                assert raised is not None, f"Expected firmware rejection for {fpath.name}"
                assert expect_substr in raised, f"Expected {expect_substr!r} in {raised!r}"
                assert st.gcode_state == "IDLE" and st.print_error != 0 and len(st.hms) == 1
        finally:
            pm.close()
            st.stop_print_simulation()
            await printer.stop()

    asyncio.run(_exercise())


def test_camera_tls_jpeg_6000_auth_and_single_client_contention(tmp_path):
    """Real cloud/camera.py :6000 TLS JPEG client against VirtualBambuPrinter: frames, AuthDropped, single-client lock."""
    st = vp.VirtualPrinterState(model="A1_MINI", ams_preset="ams_lite", access_code="77665544")
    _, crt, key = vp.ensure_sim_certs(tmp_path / "certs", st.serial)

    async def _exercise():
        printer = vp.VirtualBambuPrinter(
            st, crt, key, bind_ip="127.0.0.1",
            mqtt_port=None, bind_plain_port=None, bind_tls_port=None, ftps_port=None,
            camera_tls_port=0, camera_fps=12.0, enable_ssdp=False,
        )
        await printer.start()
        cam_port = printer.actual_ports["camera_tls"]
        pr_cfg = {
            "id": "desk-a1m", "name": "Desk A1 mini", "model": "A1_MINI",
            "ip": "127.0.0.1", "serial": st.serial, "access_code": "77665544",
            "camera_port": cam_port, "gateway_url": "", "bsgui_url": "",
        }
        pm = printers.PrinterManager(printers=[pr_cfg])
        try:
            # 1. Valid snapshot through PrinterManager -> cloud.camera.tls_jpeg_frames
            jpg, stamp = await asyncio.to_thread(pm.fetch_camera_snapshot, pr_cfg, 5.0, "liveview")
            assert jpg and jpg.startswith(b"\xff\xd8") and jpg.endswith(b"\xff\xd9")
            assert stamp is not None

            # 2. Wrong access code triggers AuthDropped immediately
            def _try_bad_auth():
                gen = cloud_camera.tls_jpeg_frames(ip="127.0.0.1", code="wrongcode", port=cam_port, timeout=3.0)
                try:
                    next(gen)
                finally:
                    gen.close()

            auth_failed = False
            try:
                await asyncio.to_thread(_try_bad_auth)
            except cloud_camera.AuthDropped:
                auth_failed = True
            assert auth_failed is True

            # 3. Single-client hardware contention: second concurrent stream is rejected until first closes
            def _test_contention():
                g1 = cloud_camera.tls_jpeg_frames(ip="127.0.0.1", code="77665544", port=cam_port, timeout=3.0)
                f1 = next(g1)
                assert f1.startswith(b"\xff\xd8")
                g2 = cloud_camera.tls_jpeg_frames(ip="127.0.0.1", code="77665544", port=cam_port, timeout=3.0)
                blocked = False
                try:
                    next(g2)
                except (cloud_camera.AuthDropped, ConnectionError):
                    blocked = True
                finally:
                    g2.close()
                g1.close()
                time.sleep(0.15)
                g3 = cloud_camera.tls_jpeg_frames(ip="127.0.0.1", code="77665544", port=cam_port, timeout=3.0)
                try:
                    f3 = next(g3)
                    assert f3.startswith(b"\xff\xd8")
                finally:
                    g3.close()
                return blocked

            assert await asyncio.to_thread(_test_contention) is True
        finally:
            pm.close()
            await printer.stop()

    asyncio.run(_exercise())


def test_camera_rtsps_322_multicam_and_auth_with_real_ffmpeg(tmp_path):
    """Real cloud/camera.py :322 RTSPS (ffmpeg) decodes liveview, nozzle & birdseye and fails closed on bad auth."""
    if not shutil.which("ffmpeg"):
        return
    st = vp.VirtualPrinterState(model="H2D", ams_preset="ams_2pro_ht", access_code="supersecret42")
    _, crt, key = vp.ensure_sim_certs(tmp_path / "certs", st.serial)

    async def _exercise():
        printer = vp.VirtualBambuPrinter(
            st, crt, key, bind_ip="127.0.0.1",
            mqtt_port=None, bind_plain_port=None, bind_tls_port=None, ftps_port=None,
            camera_rtsps_port=0, camera_fps=10.0, enable_ssdp=False,
        )
        await printer.start()
        rtsps_port = printer.actual_ports["camera_rtsps"]
        pr_cfg = {
            "id": "lab-h2d", "name": "Lab H2D", "model": "H2D",
            "ip": "127.0.0.1", "serial": st.serial, "access_code": "supersecret42",
            "camera_port": rtsps_port, "gateway_url": "", "bsgui_url": "",
        }
        pm = printers.PrinterManager(printers=[pr_cfg])
        try:
            snaps = {}
            for cam in ("liveview", "nozzle", "birdseye"):
                jpg, stamp = await asyncio.to_thread(pm.fetch_camera_snapshot, pr_cfg, 8.0, cam)
                assert jpg and jpg.startswith(b"\xff\xd8") and jpg.endswith(b"\xff\xd9"), f"failed RTSPS cam {cam}"
                assert stamp is not None
                snaps[cam] = jpg
            assert snaps["liveview"] != snaps["nozzle"] and snaps["nozzle"] != snaps["birdseye"]

            # Wrong access code -> AuthDropped with secret redacted
            def _bad_rtsps():
                gen = cloud_camera.rtsps_frames(
                    ip="127.0.0.1", code="wrongsecret99", cam="liveview", port=rtsps_port, timeout=5.0,
                )
                try:
                    next(gen)
                finally:
                    gen.close()

            err_msg = None
            try:
                await asyncio.to_thread(_bad_rtsps)
            except cloud_camera.AuthDropped as e:
                err_msg = str(e)
            assert err_msg is not None
            assert "wrongsecret99" not in err_msg
        finally:
            pm.close()
            await printer.stop()

    asyncio.run(_exercise())


def test_lan_chaos_wrong_code_and_disconnect_reconnect(tmp_path):
    """Verify MQTT auth rejection, secret redaction, disconnect detection, and automatic reconnect."""
    st = vp.VirtualPrinterState(model="X1C", ams_preset="ams_4", access_code="correct99")
    _, crt, key = vp.ensure_sim_certs(tmp_path / "certs", st.serial)

    async def _exercise():
        printer = vp.VirtualBambuPrinter(
            st, crt, key, bind_ip="127.0.0.1",
            mqtt_port=0, bind_plain_port=None, bind_tls_port=None, ftps_port=None,
            enable_ssdp=False,
        )
        await printer.start()
        mqtt_port = printer.actual_ports["mqtt"]
        bad_cfg = {
            "id": "x1c-bad", "name": "X1C Bad", "model": "X1C",
            "ip": "127.0.0.1", "serial": st.serial, "access_code": "badpass88",
            "mqtt_port": mqtt_port, "gateway_url": "", "bsgui_url": "",
        }
        good_cfg = {
            "id": "x1c-ok", "name": "X1C OK", "model": "X1C",
            "ip": "127.0.0.1", "serial": st.serial, "access_code": "correct99",
            "mqtt_port": mqtt_port, "gateway_url": "", "bsgui_url": "",
        }
        pm = printers.PrinterManager(printers=[bad_cfg, good_cfg], ams_cache_path=str(tmp_path / "ams.json"))
        try:
            # 1. Bad access code fails closed and never leaks password
            s_bad = await asyncio.to_thread(pm.get_status, bad_cfg, True)
            assert s_bad["connected"] is False and s_bad["state"] == "OFFLINE"
            assert "badpass88" not in str(s_bad.get("gateway_error") or "")

            # 2. Good client connects (4x AMS = 15 loaded AMS trays: 4+4+4+3)
            s_ok = await asyncio.to_thread(pm.get_status, good_cfg, True, {})
            ok_ams = [t for t in s_ok["trays"] if t["slot"] != "EXT"]
            assert s_ok["connected"] is True and len(ok_ams) == 15

            # 3. Drop printer offline -> client detects disconnect immediately
            st.offline = True
            await printer.broadcast_status()
            await asyncio.sleep(0.2)
            s_down = await asyncio.to_thread(pm.get_status, good_cfg, True)
            assert s_down["connected"] is False and s_down["state"] == "OFFLINE"

            # 4. Bring printer back online -> client reconnects automatically
            st.offline = False
            reconnected = False
            for _ in range(25):
                await asyncio.sleep(0.15)
                s_up = await asyncio.to_thread(pm.get_status, good_cfg, True)
                if s_up["connected"]:
                    reconnected = True
                    break
            assert reconnected is True
        finally:
            pm.close()
            await printer.stop()

    asyncio.run(_exercise())


def test_sim_farm_generates_pure_lan_printers_json(tmp_path):
    """bin/sim-farm writes pure direct-LAN configs (no gateway_url, no bsgui_url, no sim flag) with 0600 perms."""
    sim_farm = _load_sim_farm()
    cfg_path = tmp_path / "printers.json"
    cfg_path.write_text(json.dumps({"printers": [
        {"id": "p1s-real", "name": "Real P1S", "model": "P1S",
         "gateway_url": "http://127.0.0.1:8010", "bsgui_url": "http://127.0.0.1:8011", "smart_plug_id": 1},
    ]}), encoding="utf-8")

    sim_farm.enable_in_bambuild(cfg_path, base_port=8910)
    if os.name != "nt":
        if sys.platform != "win32":
            assert (os.stat(cfg_path).st_mode & 0o777) == 0o600
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))["printers"]
    assert len(raw) == 6 and raw[0]["id"] == "p1s-real"

    for entry in raw[1:]:
        assert "sim" not in entry
        assert "gateway_url" not in entry
        assert "bsgui_url" not in entry
        assert entry["ip"] == "127.0.0.1"
        assert entry["serial"] and entry["access_code"]
        assert entry["mqtt_port"] >= 9010 and entry["ftps_port"] >= 9110 and entry["camera_port"] >= 9210

    # load_printers must NOT inherit default localhost gateway/bsgui for LAN entries
    loaded = {p["id"]: p for p in printers.load_printers(str(cfg_path))}
    assert loaded["p1s-real"]["gateway_url"] == "http://127.0.0.1:8010"
    for pid in sim_farm.DEFAULT_FARM_IDS:
        assert loaded[pid]["gateway_url"] == ""
        assert loaded[pid]["bsgui_url"] == ""
        assert printers.PrinterManager._is_direct_lan(loaded[pid]) is True

    # disable_in_bambuild cleanly removes only farm entries and preserves real printer
    rem = sim_farm.disable_in_bambuild(cfg_path)
    assert rem["removed"] == 5 and rem["printers"] == ["p1s-real"]


def test_lan_device_controls_drying_motion_fans_and_rack_batch_load_unload(tmp_path):
    """Real TLS MQTT E2E: fans, homing/jog, cold-extrusion guard, AMS drying, and P3C/H3C batch load/unload."""
    st_h3c = vp.VirtualPrinterState(model="H3C", ams_preset="ams_3h", access_code="h3ccode1")
    st_p3c = vp.VirtualPrinterState(model="P3C", ams_preset="ams_3p", access_code="p3ccode1")
    _, crt_h, key_h = vp.ensure_sim_certs(tmp_path / "certs", st_h3c.serial)
    _, crt_p, key_p = vp.ensure_sim_certs(tmp_path / "certs", st_p3c.serial)

    async def _exercise():
        pr_h3c = vp.VirtualBambuPrinter(
            st_h3c, crt_h, key_h, bind_ip="127.0.0.1",
            mqtt_port=0, bind_plain_port=None, bind_tls_port=None, ftps_port=None, enable_ssdp=False,
        )
        pr_p3c = vp.VirtualBambuPrinter(
            st_p3c, crt_p, key_p, bind_ip="127.0.0.1",
            mqtt_port=0, bind_plain_port=None, bind_tls_port=None, ftps_port=None, enable_ssdp=False,
        )
        await pr_h3c.start()
        await pr_p3c.start()
        cfg_h3c = {
            "id": "lab-h3c", "name": "Lab H3C", "model": "H3C",
            "ip": "127.0.0.1", "serial": st_h3c.serial, "access_code": "h3ccode1",
            "mqtt_port": pr_h3c.actual_ports["mqtt"], "gateway_url": "", "bsgui_url": "",
        }
        cfg_p3c = {
            "id": "lab-p3c", "name": "Lab P3C", "model": "P3C",
            "ip": "127.0.0.1", "serial": st_p3c.serial, "access_code": "p3ccode1",
            "mqtt_port": pr_p3c.actual_ports["mqtt"], "gateway_url": "", "bsgui_url": "",
        }
        pm = printers.PrinterManager(printers=[cfg_h3c, cfg_p3c], ams_cache_path=str(tmp_path / "ams.json"))
        try:
            # 1. Fans over real LAN MQTT (M106 P1/P2/P3)
            await asyncio.to_thread(pm.set_fan, cfg_h3c, "part", 80)
            await asyncio.to_thread(pm.set_fan, cfg_h3c, "aux", 40)
            await asyncio.to_thread(pm.set_fan, cfg_h3c, "chamber", 60)
            s_h = await asyncio.to_thread(pm.get_status, cfg_h3c, False, {})
            for _ in range(20):
                if abs(s_h["fans"]["chamber"] - 60.0) <= 7.0:
                    break
                await asyncio.sleep(0.05)
                s_h = await asyncio.to_thread(pm.get_status, cfg_h3c, False, {})
            assert abs(s_h["fans"]["part"] - 80.0) <= 7.0
            assert abs(s_h["fans"]["aux"] - 40.0) <= 7.0
            assert abs(s_h["fans"]["chamber"] - 60.0) <= 7.0

            # 2. Homing, Jog, and fail-closed Cold-Extrusion guard (< 170C blocked, >= 170C succeeds)
            await asyncio.to_thread(pm.home_axes, cfg_h3c, "XYZ")
            assert st_h3c.homed is True and st_h3c.pos_mm == [0.0, 0.0, 0.0]
            await asyncio.to_thread(pm.jog_axis, cfg_h3c, "X", 10.0)
            await asyncio.to_thread(pm.jog_axis, cfg_h3c, "Z", 5.0)
            assert st_h3c.pos_mm[0] == 10.0 and st_h3c.pos_mm[2] == 5.0

            cold_err = None
            try:
                await asyncio.to_thread(pm.extrude_filament, cfg_h3c, 10.0)
            except ValueError as e:
                cold_err = str(e)
            assert cold_err and "170" in cold_err

            # Heat nozzle >= 170C and extrude succeeds
            st_h3c.nozzle_temper = 215.0
            await pr_h3c.broadcast_status()
            await asyncio.sleep(0.15)
            ext_res = await asyncio.to_thread(pm.extrude_filament, cfg_h3c, 10.0)
            assert ext_res["ok"] is True

            # 3. AMS Drying on H3C (AMS 3H unit 32 -> drying supported, max 65C) vs P3C (AMS 3P -> rejected)
            assert s_h["ams_units"][0]["can_dry"] is True and s_h["ams_units"][0]["max_dry_temp_c"] == 65
            await asyncio.to_thread(pm.ams_dry, cfg_h3c, 32, True, 60, 8, True)
            s_dry = await asyncio.to_thread(pm.get_status, cfg_h3c, False, {})
            assert s_dry["drying"] is True and s_dry["ams_units"][0]["dry_time"] == 480
            await asyncio.to_thread(pm.ams_dry, cfg_h3c, 32, False)
            s_nodry = await asyncio.to_thread(pm.get_status, cfg_h3c, False, {})
            assert s_nodry["drying"] is False and s_nodry["ams_units"][0]["dry_time"] == 0

            p3c_dry_err = None
            try:
                await asyncio.to_thread(pm.ams_dry, cfg_p3c, 33, True, 55, 8)
            except ValueError as e:
                p3c_dry_err = str(e)
            assert p3c_dry_err and "does not support active drying" in p3c_dry_err

            # 4. P3C (AMS 3P) multi-slot Batch Unload & Batch Load via multi_slot_ams_change_filament
            s_p0 = await asyncio.to_thread(pm.get_status, cfg_p3c, False, {})
            assert s_p0["ams_units"][0]["is_rack"] is True and s_p0["ams_units"][0]["is_manual_assist"] is True
            assert all(t["in_hotend"] is True for t in s_p0["trays"] if t["slot"] != "EXT")

            await asyncio.to_thread(pm.ams_load_slots, cfg_p3c, ["A1", "A3", "A5"], False)
            for _ in range(30):
                await asyncio.sleep(0.15)
                s_p1 = await asyncio.to_thread(pm.get_status, cfg_p3c, False, {})
                by_slot = {t["slot"]: t.get("in_hotend") for t in s_p1["trays"] if t["slot"] != "EXT"}
                if not s_p1["ams_scanning"] and by_slot.get("A1") is False and by_slot.get("A3") is False and by_slot.get("A5") is False:
                    break
            by_slot = {t["slot"]: t.get("in_hotend") for t in s_p1["trays"] if t["slot"] != "EXT"}
            assert by_slot["A1"] is False and by_slot["A3"] is False and by_slot["A5"] is False
            assert by_slot["A2"] is True and by_slot["A4"] is True and by_slot["A7"] is True

            # Batch load back A1 and A5 (leaving A3 unloaded)
            await asyncio.to_thread(pm.ams_load_slots, cfg_p3c, ["A1", "A5"], True)
            for _ in range(30):
                await asyncio.sleep(0.15)
                s_p2 = await asyncio.to_thread(pm.get_status, cfg_p3c, False, {})
                by_slot2 = {t["slot"]: t.get("in_hotend") for t in s_p2["trays"] if t["slot"] != "EXT"}
                if not s_p2["ams_scanning"] and by_slot2.get("A1") is True and by_slot2.get("A5") is True:
                    break
            by_slot2 = {t["slot"]: t.get("in_hotend") for t in s_p2["trays"] if t["slot"] != "EXT"}
            assert by_slot2["A1"] is True and by_slot2["A5"] is True and by_slot2["A3"] is False
        finally:
            pm.close()
            await pr_h3c.stop()
            await pr_p3c.stop()

    asyncio.run(_exercise())


def test_mqtt_reader_partial_trickle_varint_cap_and_pingresp_loss(tmp_path):
    """MqttPacketReader survives partial packets across timeouts, enforces caps, and detects PINGRESP loss."""
    import socket
    import ssl
    import threading

    # 1. Partial-packet trickle across >0.5s socket.timeout never drops framing bytes
    a, b = socket.socketpair()
    try:
        reader = bambu_cloud.MqttPacketReader()
        pkt = bambu_cloud.pkt_publish("device/SER1/report", b'{"print":{"layer_num":77,"gcode_state":"RUNNING"}}')
        a.sendall(pkt[:4])
        b.settimeout(0.15)
        timed_out = 0
        t0 = time.monotonic()
        while time.monotonic() - t0 < 0.55:
            try:
                reader.read_packet(b)
                raise AssertionError("incomplete packet must not decode early")
            except socket.timeout:
                timed_out += 1
        assert timed_out >= 3
        a.sendall(pkt[4:17])
        try:
            reader.read_packet(b)
            raise AssertionError("still-incomplete packet must wait for remainder")
        except socket.timeout:
            pass
        a.sendall(pkt[17:])
        typ, flags, body = reader.read_packet(b)
        topic, payload = bambu_cloud.parse_publish(flags, body)
        assert typ == 3 and topic == "device/SER1/report"
        assert json.loads(payload)["print"]["layer_num"] == 77
    finally:
        a.close()
        b.close()

    # 2. Oversized 5-byte varint & >cap remaining length raise MqttFramingError immediately
    a, b = socket.socketpair()
    try:
        reader = bambu_cloud.MqttPacketReader(max_packet_bytes=1024)
        a.sendall(bytes([0x30, 0x80, 0x80, 0x80, 0x80, 0x01]))
        raised = None
        try:
            reader.read_packet(b)
        except bambu_cloud.MqttFramingError as e:
            raised = str(e)
        assert raised is not None and "4 bytes" in raised
    finally:
        a.close()
        b.close()

    a, b = socket.socketpair()
    try:
        reader = bambu_cloud.MqttPacketReader(max_packet_bytes=64)
        a.sendall(bytes([0x30]) + bambu_cloud._len(128) + b"x" * 10)
        raised = None
        try:
            reader.read_packet(b)
        except bambu_cloud.MqttFramingError as e:
            raised = str(e)
        assert raised is not None and "exceeds limit" in raised
    finally:
        a.close()
        b.close()

    # 3. PINGRESP loss triggers disconnect (_connected=False) and clean reconnect
    _, crt, key = vp.ensure_sim_certs(tmp_path / "certs", "PINGTEST001")
    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.load_cert_chain(certfile=str(crt), keyfile=str(key))
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]

    conn_count = [0]
    ping_seen = threading.Event()
    reconnected_ev = threading.Event()
    stop_srv = threading.Event()

    def _broker():
        srv.settimeout(0.2)
        while not stop_srv.is_set():
            try:
                raw, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            conn_count[0] += 1
            idx = conn_count[0]
            try:
                s = srv_ctx.wrap_socket(raw, server_side=True)
            except Exception:
                raw.close()
                continue
            try:
                s.settimeout(0.2)
                rdr = bambu_cloud.MqttPacketReader()
                # Expect CONNECT -> reply CONNACK rc=0
                typ, _, _ = rdr.read_packet(s)
                assert typ == 1
                s.sendall(bytes([0x20, 0x02, 0x00, 0x00]))
                # Send an initial push_status so client reports connected=True
                s.sendall(bambu_cloud.pkt_publish(
                    "device/PINGTEST001/report",
                    json.dumps({"print": {"command": "push_status", "gcode_state": "IDLE"}}).encode(),
                ))
                if idx >= 2:
                    reconnected_ev.set()
                while not stop_srv.is_set():
                    try:
                        t, _, _ = rdr.read_packet(s)
                    except socket.timeout:
                        continue
                    except (OSError, ConnectionError):
                        break
                    if t == 12:  # PINGREQ
                        ping_seen.set()
                        if idx >= 2:
                            s.sendall(bytes([0xD0, 0x00]))  # reply PINGRESP on 2nd conn only
            finally:
                try:
                    s.close()
                except OSError:
                    pass

    th = threading.Thread(target=_broker, daemon=True)
    th.start()
    orig_ping_every = cloud_lan.PING_EVERY_S
    orig_ping_timeout = cloud_lan.PING_TIMEOUT_S
    client = cloud_lan.BambuLanClient("127.0.0.1", "PINGTEST001", "12345678", mqtt_port=port)
    try:
        cloud_lan.PING_EVERY_S = 0.25
        cloud_lan.PING_TIMEOUT_S = 0.35
        st0 = client.get_status(wait_initial_s=3.0)
        assert st0["connected"] is True
        assert ping_seen.wait(timeout=2.5), "client did not send PINGREQ"
        # Wait for PINGRESP timeout to force disconnect and reconnect
        assert reconnected_ev.wait(timeout=4.0), "client did not reconnect after missing PINGRESP"
        assert conn_count[0] >= 2
    finally:
        client.close()
        stop_srv.set()
        srv.close()
        th.join(timeout=2.0)
        cloud_lan.PING_EVERY_S = orig_ping_every
        cloud_lan.PING_TIMEOUT_S = orig_ping_timeout


def test_send_print_fails_closed_on_ack_timeout_without_prepare_or_running(tmp_path):
    """BambuLanClient.send_print raises LanPrinterError/AdapterError when ack times out without PREPARE/RUNNING."""
    good_3mf = tmp_path / "noack.gcode.3mf"
    _make_gcode_3mf(good_3mf, "; total layer number: 5\nM140 S60\nM104 S210\nG1 X50 Y50 Z0.2 E1.0\n")

    st = vp.VirtualPrinterState(model="P1S", ams_preset="ams_1", access_code="55667788", strict_ftps=True)
    _, crt, key = vp.ensure_sim_certs(tmp_path / "certs", st.serial)

    async def _exercise():
        printer = vp.VirtualBambuPrinter(
            st, crt, key, bind_ip="127.0.0.1",
            mqtt_port=0, bind_plain_port=None, bind_tls_port=None, ftps_port=0,
            enable_ssdp=False, upload_dir=tmp_path / "uploads",
        )
        await printer.start()
        pr_cfg = {
            "id": "p1s-noack", "name": "P1S NoAck", "model": "P1S",
            "ip": "127.0.0.1", "serial": st.serial, "access_code": "55667788",
            "mqtt_port": printer.actual_ports["mqtt"], "ftps_port": printer.actual_ports["ftps"],
            "gateway_url": "", "bsgui_url": "",
        }
        pm = printers.PrinterManager(printers=[pr_cfg], ams_cache_path=str(tmp_path / "ams.json"))
        orig_ack_timeout = cloud_lan.SEND_PRINT_ACK_TIMEOUT_S
        orig_handle = st.handle_command
        try:
            cloud_lan.SEND_PRINT_ACK_TIMEOUT_S = 0.4
            assert (await asyncio.to_thread(pm.get_status, pr_cfg, False))["connected"] is True

            # 1. Swallow project_file completely (no ack, stays IDLE) -> MUST fail closed!
            def _drop_project_file(msg):
                if isinstance(msg, dict) and (msg.get("print") or {}).get("command") == "project_file":
                    return None
                return orig_handle(msg)

            st.handle_command = _drop_project_file
            raised = None
            try:
                await asyncio.to_thread(pm.send_print, pr_cfg, str(good_3mf), 1, ["A1"], True, False)
            except printers.AdapterError as e:
                raised = str(e)
            assert raised is not None and "No print acknowledgement" in raised

            # 2. If ack is dropped BUT live push_status transitions to PREPARE for this subtask, succeed!
            def _no_ack_but_prepare(msg):
                if isinstance(msg, dict) and (msg.get("print") or {}).get("command") == "project_file":
                    p = msg["print"]
                    st.gcode_state = "PREPARE"
                    st.subtask_name = str(p.get("subtask_name") or "")
                    st.total_layer_num = 5
                    return st.build_push_status()
                return orig_handle(msg)

            st.handle_command = _no_ack_but_prepare
            ok_res = await asyncio.to_thread(pm.send_print, pr_cfg, str(good_3mf), 1, ["A1"], True, False)
            assert ok_res["ok"] is True and ok_res["sent"] is True and ok_res["state"] == "PREPARE" and ok_res["ack"] is None
        finally:
            st.handle_command = orig_handle
            cloud_lan.SEND_PRINT_ACK_TIMEOUT_S = orig_ack_timeout
            pm.close()
            st.stop_print_simulation()
            await printer.stop()

    asyncio.run(_exercise())


def test_socket_close_on_tls_error_camera_worker_fast_stop_and_6000_sharing(tmp_path):
    """TLS wrap failure closes raw socket, _CameraStreamWorker.stop() kills stalled proc <1s, :6000 shares frames."""
    import socket
    import subprocess
    import sys
    import threading
    from unittest import mock

    # 1. Plain TCP server returning garbage breaks TLS wrap -> raw socket MUST be closed
    plain_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    plain_srv.bind(("127.0.0.1", 0))
    plain_srv.listen(2)
    plain_port = plain_srv.getsockname()[1]

    def _garbage():
        try:
            conn, _ = plain_srv.accept()
            conn.sendall(b"NOT-TLS-GARBAGE\r\n")
            conn.close()
        except OSError:
            pass

    th = threading.Thread(target=_garbage, daemon=True)
    th.start()
    created_socks = []
    real_create_conn = socket.create_connection

    def _track_conn(*a, **kw):
        s = real_create_conn(*a, **kw)
        created_socks.append(s)
        return s

    try:
        with mock.patch.object(socket, "create_connection", side_effect=_track_conn):
            gen = cloud_camera.tls_jpeg_frames(ip="127.0.0.1", code="12345678", port=plain_port, timeout=2.0)
            failed = False
            try:
                next(gen)
            except Exception:
                failed = True
            assert failed is True
        assert len(created_socks) == 1
        assert created_socks[0].fileno() == -1, "raw socket leaked when TLS wrap_socket failed"
    finally:
        plain_srv.close()
        th.join(timeout=1.0)

    # 2. _CameraStreamWorker.stop() terminates a stalled child process immediately (<1s)
    proc_started = threading.Event()

    def _stalled_frames(_src, timeout=12.0, on_proc=None):
        p = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if on_proc is not None:
            on_proc(p)
        proc_started.set()
        try:
            p.stdout.read()  # blocks until p is terminated/killed!
        finally:
            if on_proc is not None:
                on_proc(None)
            try:
                p.kill()
                p.wait(timeout=1)
            except Exception:
                pass
            for pipe in (p.stdout, p.stderr):
                if pipe:
                    pipe.close()
        return
        yield  # pragma: no cover

    with mock.patch.object(cloud_camera, "open_camera_frames", side_effect=_stalled_frames):
        w = printers._CameraStreamWorker({"type": "bambu_rtsps"}, ("bambu_rtsps", "127.0.0.1", 322, "liveview", None))
        w.start()
        assert proc_started.wait(timeout=2.0)
        t0 = time.monotonic()
        w.stop()
        w._thread.join(timeout=2.0)
        elapsed = time.monotonic() - t0
        assert not w._thread.is_alive(), "camera worker thread hung after stop()"
        assert elapsed < 1.5, f"camera worker stop took too long: {elapsed:.2f}s"

    # 3. Single-client :6000 MJPEG stream + concurrent fetch_camera_snapshot never collide
    st = vp.VirtualPrinterState(model="P1S", ams_preset="ams_1", access_code="33445566")
    _, crt, key = vp.ensure_sim_certs(tmp_path / "certs", st.serial)

    async def _share_6000():
        printer = vp.VirtualBambuPrinter(
            st, crt, key, bind_ip="127.0.0.1",
            mqtt_port=None, bind_plain_port=None, bind_tls_port=None, ftps_port=None,
            camera_tls_port=0, camera_fps=12.0, enable_ssdp=False,
        )
        await printer.start()
        pr_cfg = {
            "id": "p1s-cam", "name": "P1S Cam", "model": "P1S",
            "ip": "127.0.0.1", "serial": st.serial, "access_code": "33445566",
            "camera_port": printer.actual_ports["camera_tls"], "gateway_url": "", "bsgui_url": "",
        }
        pm = printers.PrinterManager(printers=[pr_cfg])
        try:
            def _run_stream_and_snap():
                g = pm.iter_camera_mjpeg_frames(pr_cfg, cam="liveview", timeout=3.0)
                try:
                    f1 = next(g)
                    assert f1.startswith(b"\xff\xd8")
                    # Clear cache timestamp slightly past 1.5s to verify active-stream sharing path
                    ck = ("p1s-cam", "liveview")
                    ts, raw, stamp = pm._cam_cache[ck]
                    pm._cam_cache[ck] = (ts - 2.0, raw, stamp)
                    snap, s_stamp = pm.fetch_camera_snapshot(pr_cfg, timeout=3.0, cam="liveview")
                    assert snap and snap.startswith(b"\xff\xd8") and s_stamp is not None
                    f2 = next(g)
                    assert f2.startswith(b"\xff\xd8")
                finally:
                    g.close()
                # After closing stream, single-client :6000 is released cleanly
                assert not pm._active_tls_streams
            await asyncio.to_thread(_run_stream_and_snap)
        finally:
            pm.close()
            await printer.stop()

    asyncio.run(_share_6000())


def test_dual_nozzle_m104_t0_when_right_nozzle_active(tmp_path):
    """set_nozzle_temp(..., 'left') emits M104 T0 so H2D never heats T1 when active_nozzle == 1."""
    st = vp.VirtualPrinterState(model="H2D", ams_preset="ams_2pro_ht", access_code="99887766")
    _, crt, key = vp.ensure_sim_certs(tmp_path / "certs", st.serial)

    async def _exercise():
        printer = vp.VirtualBambuPrinter(
            st, crt, key, bind_ip="127.0.0.1",
            mqtt_port=0, bind_plain_port=None, bind_tls_port=None, ftps_port=None, enable_ssdp=False,
        )
        await printer.start()
        pr_cfg = {
            "id": "h2d-dual", "name": "H2D Dual", "model": "H2D",
            "ip": "127.0.0.1", "serial": st.serial, "access_code": "99887766",
            "mqtt_port": printer.actual_ports["mqtt"], "gateway_url": "", "bsgui_url": "",
        }
        pm = printers.PrinterManager(printers=[pr_cfg], ams_cache_path=str(tmp_path / "ams.json"))
        try:
            assert (await asyncio.to_thread(pm.get_status, pr_cfg, False))["connected"] is True
            st.active_nozzle = 1
            st.nozzle_target_temper = 0.0
            st.nozzle_right_target_temper = 0.0
            await printer.broadcast_status()
            await asyncio.sleep(0.15)

            # Explicit left nozzle MUST emit M104 T0 and heat T0 (not active T1!)
            await asyncio.to_thread(pm.set_nozzle_temp, pr_cfg, 225, "left")
            assert st.nozzle_target_temper == 225.0
            assert st.nozzle_right_target_temper == 0.0

            # Bare M104 (nozzle=None) targets active_nozzle == 1 (firmware parity)
            await asyncio.to_thread(pm.set_nozzle_temp, pr_cfg, 240, None)
            assert st.nozzle_right_target_temper == 240.0
        finally:
            pm.close()
            await printer.stop()

    asyncio.run(_exercise())


def test_r1_send_print_no_false_confirm_on_already_running_same_name_and_6000_multi_viewer(tmp_path):
    """(1) send_print rejects unrelated temp delta from already-RUNNING same-name job; (2) 2 concurrent :6000 viewers + snapshot never deadlock."""
    from unittest import mock
    from cloud import lan_printer as cloud_lan

    # 1. send_print with ack=None when printer was ALREADY RUNNING the same subtask_name
    gfile = tmp_path / "benchy.gcode.3mf"
    gfile.write_bytes(b"PK\x03\x04fake")
    cli = cloud_lan.BambuLanClient("127.0.0.1", "01P00A000000099", "12345678")
    cli._connected = True
    cli._status_seq = 10
    cli._raw_print = {
        "gcode_state": "RUNNING",
        "subtask_name": "benchy",
        "gcode_file": "benchy.gcode.3mf",
        "mc_percent": 42,
    }

    def _emit_temp_delta(payload, **kw):
        with cli._lock:
            cli._raw_print["nozzle_temper"] = 219.5
            cli._status_seq += 1
        return None

    with mock.patch.object(cloud_lan, "upload_ftps", return_value={"remote_name": "benchy.gcode.3mf", "bytes": 10}), \
         mock.patch.object(cli, "_publish", side_effect=_emit_temp_delta):
        try:
            cli.send_print(str(gfile))
            assert False, "send_print must NOT false-confirm on already-RUNNING same-name job delta"
        except cloud_lan.LanPrinterError as exc:
            assert "No print acknowledgement" in str(exc)

    # Fresh transition from IDLE -> PREPARE with ack=None DOES confirm
    cli._raw_print = {"gcode_state": "IDLE", "subtask_name": "", "gcode_file": ""}

    def _emit_fresh_start(payload, **kw):
        with cli._lock:
            cli._raw_print.update({"gcode_state": "PREPARE", "subtask_name": "benchy", "total_layer_num": 120})
            cli._status_seq += 1
        return None

    with mock.patch.object(cloud_lan, "upload_ftps", return_value={"remote_name": "benchy.gcode.3mf", "bytes": 10}), \
         mock.patch.object(cli, "_publish", side_effect=_emit_fresh_start):
        ok_res = cli.send_print(str(gfile))
        assert ok_res["ok"] is True and ok_res["state"] == "PREPARE" and ok_res["layers"] == 120

    # 2. Two concurrent :6000 MJPEG stream viewers + snapshot share the single leader cleanly
    st = vp.VirtualPrinterState(model="P1S", ams_preset="ams_1", access_code="44556677")
    _, crt, key = vp.ensure_sim_certs(tmp_path / "certs2", st.serial)

    async def _multi_6000():
        printer = vp.VirtualBambuPrinter(
            st, crt, key, bind_ip="127.0.0.1",
            mqtt_port=None, bind_plain_port=None, bind_tls_port=None, ftps_port=None,
            camera_tls_port=0, camera_fps=15.0, enable_ssdp=False,
        )
        await printer.start()
        pr_cfg = {
            "id": "p1s-cam-multi", "name": "P1S Multi", "model": "P1S",
            "ip": "127.0.0.1", "serial": st.serial, "access_code": "44556677",
            "camera_port": printer.actual_ports["camera_tls"], "gateway_url": "", "bsgui_url": "",
        }
        pm = printers.PrinterManager(printers=[pr_cfg])
        try:
            def _exercise_concurrent():
                import threading
                g1 = pm.iter_camera_mjpeg_frames(pr_cfg, cam="liveview", timeout=3.0)
                viewer2_frames = []
                snap_holder = []
                try:
                    # Leader consumes first frame so stream is active
                    assert next(g1).startswith(b"\xff\xd8")

                    def _viewer2():
                        g2 = pm.iter_camera_mjpeg_frames(pr_cfg, cam="liveview", timeout=2.0)
                        try:
                            viewer2_frames.append(next(g2))
                            viewer2_frames.append(next(g2))
                        finally:
                            g2.close()

                    t2 = threading.Thread(target=_viewer2, daemon=True)
                    t2.start()
                    # Pump leader frames while viewer 2 + snapshot run concurrently
                    for _ in range(5):
                        assert next(g1).startswith(b"\xff\xd8")
                    snap_jpg, _ = pm.fetch_camera_snapshot(pr_cfg, timeout=2.0, cam="liveview")
                    snap_holder.append(snap_jpg)
                    t2.join(timeout=3.0)
                finally:
                    g1.close()
                assert len(viewer2_frames) == 2 and all(f.startswith(b"\xff\xd8") for f in viewer2_frames)
                assert snap_holder and snap_holder[0] and snap_holder[0].startswith(b"\xff\xd8")
                assert not pm._active_tls_streams

            await asyncio.to_thread(_exercise_concurrent)
        finally:
            pm.close()
            await printer.stop()

    asyncio.run(_multi_6000())
