#!/usr/bin/env python3
"""Unit tests for standalone AutoPowerWatcher, VideoRecorderManager, and Dashboard API helpers."""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.realpath(__file__))
REPO = os.path.dirname(HERE)
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from workspace import auto_power, video_recorder


def _mk_status(state="IDLE", connected=True, noz=30.0, drying=False, hms=None, subtask="TestPrint"):
    return {
        "connected": connected,
        "state": state,
        "subtask_name": subtask,
        "drying": drying,
        "ams_status_main": 0,
        "temperatures": {"nozzle": noz, "bed": 25.0},
        "hms_errors": hms or [],
    }


def test_auto_power_finish_holds_for_dry_and_hot_nozzle():
    t = [0.0]
    w = auto_power.PrinterPowerWatcher("p1", policy={"enabled": True, "delay_min": 60, "cool_nozzle_c": 50}, clock=lambda: t[0])
    fired = []
    st = [_mk_status("RUNNING", noz=220.0)]
    plug = [{"state": "ON"}]

    w.step(lambda: st[0], lambda: plug[0], lambda: [], lambda: fired.append(1))
    assert not w.armed

    # Transition RUNNING -> FINISH arms countdown
    t[0] = 10.0
    st[0] = _mk_status("FINISH", noz=180.0)
    w.step(lambda: st[0], lambda: plug[0], lambda: [], lambda: fired.append(1))
    assert w.armed and w.armed["kind"] == "finish"

    # AMS drying starts -> holds (does not fire even after 2 hours)
    t[0] = 7200.0
    st[0] = _mk_status("FINISH", noz=35.0, drying=True)
    w.step(lambda: st[0], lambda: plug[0], lambda: [], lambda: fired.append(1))
    assert not fired and w.armed and "drying" in (w.armed["hold_reason"] or "").lower()

    # Drying finishes -> re-arms with fresh 60m clock
    t[0] = 7300.0
    st[0] = _mk_status("FINISH", noz=65.0, drying=False)
    w.step(lambda: st[0], lambda: plug[0], lambda: [], lambda: fired.append(1))
    assert not fired and w.armed and w.armed["kind"] == "dry"

    # Past 60m, but nozzle still 65 C >= 50 C -> waits
    t[0] = 7300.0 + 3700.0
    w.step(lambda: st[0], lambda: plug[0], lambda: [], lambda: fired.append(1))
    assert not fired and "nozzle" in (w.armed["hold_reason"] or "").lower()

    # Nozzle cools to 42 C -> fires once!
    st[0] = _mk_status("FINISH", noz=42.0, drying=False)
    w.step(lambda: st[0], lambda: plug[0], lambda: [], lambda: fired.append(1))
    assert len(fired) == 1 and not w.armed
    print("PASS test_auto_power_finish_holds_for_dry_and_hot_nozzle")


def test_auto_power_never_fires_on_user_cancel_and_waits_for_clip():
    t = [0.0]
    w = auto_power.PrinterPowerWatcher("p1", policy={"enabled": True, "delay_min": 60, "on_failure": True}, clock=lambda: t[0])
    fired = []
    st = [_mk_status("RUNNING", noz=210.0)]
    w.step(lambda: st[0], lambda: {"state": "ON"}, lambda: [], lambda: fired.append(1))

    # User-cancelled HMS 0500400E -> must NOT arm
    t[0] = 5.0
    st[0] = _mk_status("FAILED", noz=40.0, hms=[{"code": "0500_400E"}])
    w.step(lambda: st[0], lambda: {"state": "ON"}, lambda: [], lambda: fired.append(1))
    assert not w.armed and not fired

    # Genuine failure -> arms, waits for failure clip, fires once clip is ready
    t[0] = 100.0
    st[0] = _mk_status("RUNNING", noz=210.0, subtask="ArmPart")
    w.step(lambda: st[0], lambda: {"state": "ON"}, lambda: [], lambda: fired.append(1))
    t[0] = 110.0
    st[0] = _mk_status("FAILED", noz=40.0, subtask="ArmPart")
    w.step(lambda: st[0], lambda: {"state": "ON"}, lambda: [], lambda: fired.append(1), clip_ready_fn=lambda: False)
    assert w.armed and w.armed["kind"] == "failure"

    t[0] = 110.0 + 3700.0
    w.step(lambda: st[0], lambda: {"state": "ON"}, lambda: [], lambda: fired.append(1), clip_ready_fn=lambda: False)
    assert not fired and "clip" in (w.armed["hold_reason"] or "").lower()

    w.step(lambda: st[0], lambda: {"state": "ON"}, lambda: [], lambda: fired.append(1), clip_ready_fn=lambda: True)
    assert len(fired) == 1 and not w.armed
    print("PASS test_auto_power_never_fires_on_user_cancel_and_waits_for_clip")


def test_video_recorder_dedup_and_clip_safety():
    class FakePM:
        printers = [{"id": "p1", "name": "P1S", "gateway_url": "http://127.0.0.1:8010"}]
        def __init__(self):
            self.st = _mk_status("RUNNING")
            self.frame = (b"\xff\xd8\xff\xe0FAKEJPEG", "100.0")
        def get(self, pid):
            return self.printers[0]
        def get_status(self, pr, include_plug=False):
            return self.st
        def fetch_camera_snapshot(self, pr):
            return self.frame

    with tempfile.TemporaryDirectory() as td:
        pm = FakePM()
        vr = video_recorder.VideoRecorderManager(pm, videos_dir=os.path.join(td, "vids"), config_path=os.path.join(td, "auto.json"))
        vr.set_mode("p1", "hifps_fail")
        vr.tick_printer(pm.printers[0])
        assert vr.get_status("p1")["frame_count"] == 1
        # Same timestamp -> deduplicated!
        vr.tick_printer(pm.printers[0])
        assert vr.get_status("p1")["frame_count"] == 1
        # New timestamp -> recorded!
        pm.frame = (b"\xff\xd8\xff\xe0FAKEJPEG2", "105.0")
        vr.tick_printer(pm.printers[0])
        assert vr.get_status("p1")["frame_count"] == 2
        # Path traversal rejected
        assert vr.resolve_clip_path("p1", "../../etc/passwd") is None
    print("PASS test_video_recorder_dedup_and_clip_safety")


def test_gcode_bed_type_verification():
    import shutil
    import zipfile
    from workspace import server

    tmp = tempfile.mkdtemp(prefix="bam_bed_test_")
    try:
        bad_g = os.path.join(tmp, "bad.gcode.3mf")
        with zipfile.ZipFile(bad_g, "w") as z:
            z.writestr("Metadata/plate_1.gcode", "M140 S35 ;set bed temp\n; curr_bed_type = Cool Plate\n")
        assert server._read_gcode_bed_type(bad_g, 1) == ("Cool Plate", 35)

        good_g = os.path.join(tmp, "good.gcode.3mf")
        with zipfile.ZipFile(good_g, "w") as z:
            z.writestr("Metadata/plate_1.gcode", "M140 S65 ;set bed temp\n; curr_bed_type = High Temp Plate\n")
        assert server._read_gcode_bed_type(good_g, 1) == ("High Temp Plate", 65)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("PASS test_gcode_bed_type_verification")


def test_history_telemetry_capture_and_detail():
    import shutil
    import time

    class FakePM:
        printers = [{"id": "p1s-default", "name": "P1S", "gateway_url": "http://127.0.0.1:8010"}]
        def __init__(self):
            self.status = {}
            self.snap = (b"\xff\xd8\xff\xe0jpg", "t1")
        def get(self, pid):
            return self.printers[0]
        def get_status(self, pr, include_plug=False):
            return self.status
        def fetch_camera_snapshot(self, pr):
            return self.snap

    tmp = tempfile.mkdtemp(prefix="bam_hist_test_")
    try:
        pm = FakePM()
        vr = video_recorder.VideoRecorderManager(pm, videos_dir=os.path.join(tmp, "vids"), config_path=os.path.join(tmp, "auto.json"))
        vr.ffmpeg = None  # force telemetry-only history path cleanly without spawning ffmpeg
        vr.set_mode("p1s-default", "off")

        pm.status = {
            "connected": True, "state": "RUNNING", "subtask_name": "Telemetry Test Print",
            "layer_num": 1, "total_layers": 20, "progress": 5, "speed_pct": 100, "active_slot": "A1",
            "stage_label": "Printing",
            "temperatures": {"nozzle": 220.0, "nozzle_target": 220.0, "bed": 65.0, "bed_target": 65.0, "chamber": 29.0},
            "fans": {"part": 40.0, "aux": 20.0, "chamber": 60.0},
            "ams_units": [{"temp": "26.9", "humidity_pct": 14.0}],
        }
        vr.tick_printer(pm.printers[0])

        pm.status = dict(pm.status, layer_num=10, progress=50,
                         temperatures={"nozzle": 220.0, "nozzle_target": 220.0, "bed": 65.0, "bed_target": 65.0, "chamber": 33.0},
                         fans={"part": 100.0, "aux": 50.0, "chamber": 70.0})
        vr.tick_printer(pm.printers[0])

        pm.status = dict(pm.status, state="FINISH", layer_num=20, progress=100)
        vr.tick_printer(pm.printers[0])
        time.sleep(0.15)

        hist = vr.list_history()
        assert len(hist) == 1
        assert hist[0]["name"] == "Telemetry Test Print"
        assert hist[0]["has_telemetry"] is True
        assert hist[0]["sample_count"] == 2

        detail = vr.get_history_detail("p1s-default", hist[0]["clip_id"])
        assert detail is not None
        samples = detail["telemetry"]["samples"]
        assert len(samples) == 2
        assert samples[0]["b"] == 65.0 and samples[0]["fp"] == 40.0 and samples[0]["ah"] == 14.0 and samples[0]["at"] == 26.9
        assert samples[1]["c"] == 33.0 and samples[1]["fp"] == 100.0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("PASS test_history_telemetry_capture_and_detail")


def test_shared_automation_lock_poster_lock_and_unlocked_camera_io():
    import threading
    from workspace import printers

    class FakePM:
        printers = [{"id": "p1", "name": "P1S", "gateway_url": "http://127.0.0.1:8010"}]
        def __init__(self):
            self.st = _mk_status("RUNNING")
            self.vr_ref = None
            self.lock_was_free = None
        def get(self, pid):
            return self.printers[0]
        def get_status(self, pr, include_plug=False):
            return self.st
        def fetch_camera_snapshot(self, pr):
            # Verify VideoRecorderManager._lock is NOT held during network camera snapshot I/O
            acquired = self.vr_ref._lock.acquire(blocking=False)
            if acquired:
                self.vr_ref._lock.release()
            self.lock_was_free = acquired
            return (b"\xff\xd8\xff\xe0FAKEJPEG", "123.0")

    with tempfile.TemporaryDirectory() as td:
        cfg = os.path.join(td, "automation.json")
        pm = FakePM()
        vr = video_recorder.VideoRecorderManager(pm, videos_dir=os.path.join(td, "vids"), config_path=cfg)
        ap = auto_power.AutoPowerManager(pm, video_mgr=vr, config_path=cfg)
        pm.vr_ref = vr

        # 1. Concurrent automation.json writes from AutoPowerManager and VideoRecorderManager preserve both keys
        errors = []
        def _w1():
            try:
                for i in range(15):
                    ap.configure("p1", {"enabled": (i % 2 == 0), "delay_min": 30 + i})
            except Exception as e:
                errors.append(e)
        def _w2():
            try:
                for i in range(15):
                    vr.set_mode("p1", "hifps" if (i % 2 == 0) else "hifps_fail")
            except Exception as e:
                errors.append(e)
        t1 = threading.Thread(target=_w1)
        t2 = threading.Thread(target=_w2)
        t1.start(); t2.start(); t1.join(); t2.join()
        assert not errors, f"concurrent automation.json write errors: {errors}"
        store = auto_power._load_automation_store(cfg)
        assert "auto_power" in store and "p1" in store["auto_power"]
        assert "video_mode" in store and "p1" in store["video_mode"]

        # 2. tick_printer must NOT hold self._lock during fetch_camera_snapshot
        vr.set_mode("p1", "hifps")
        vr.tick_printer(pm.printers[0])
        assert pm.lock_was_free is True

        # 3. resolve_poster_path must NOT block behind self._render_lock
        pdir = vr._printer_dir("p1")
        os.makedirs(pdir, exist_ok=True)
        mp4 = os.path.join(pdir, "clip1.mp4")
        with open(mp4, "wb") as f:
            f.write(b"fake-mp4")
        vr.ffmpeg = "/bin/echo"  # non-blocking stub
        done = threading.Event()
        with vr._render_lock:
            def _poster():
                vr.resolve_poster_path("p1", "clip1")
                done.set()
            tp = threading.Thread(target=_poster)
            tp.start()
            assert done.wait(timeout=3.0), "resolve_poster_path blocked on _render_lock!"
            tp.join(timeout=1.0)

        # 4. PrinterManager.fetch_archive_source rejects unsafe archive_id values
        real_pm = printers.PrinterManager(printers=[{"id": "p1", "name": "P1S", "gateway_url": "http://127.0.0.1:8010"}])
        for bad_id in ("", "   ", "../secret", "foo/bar", "foo\\bar", "a..b", "id with spaces"):
            assert real_pm.fetch_archive_source(real_pm.printers[0], bad_id, td) is None, f"expected None for {bad_id!r}"
    print("PASS test_shared_automation_lock_poster_lock_and_unlocked_camera_io")


def test_typed_mqtt_telemetry_coercion_and_error_logging():
    import io
    import shutil
    import time

    # Direct helper checks
    assert video_recorder._to_float("26.9") == 26.9
    assert video_recorder._to_float(" 60.5 ", 1) == 60.5
    assert video_recorder._to_float("NaN") is None
    assert video_recorder._to_float("inf") is None
    assert video_recorder._to_float("N/A") is None
    assert video_recorder._to_float(True) is None
    assert video_recorder._to_float(None) is None
    assert video_recorder._to_int("42") == 42
    assert video_recorder._to_int("42.0") == 42
    assert video_recorder._to_int("bad") is None
    assert video_recorder._to_int(False) is None

    class FakePM:
        printers = [{"id": "p1s-str", "name": "P1S", "gateway_url": "http://127.0.0.1:8010"}]
        def __init__(self):
            self.status = {}
        def get(self, pid):
            return self.printers[0]
        def get_status(self, pr, include_plug=False):
            return self.status
        def fetch_camera_snapshot(self, pr):
            return None, None

    tmp = tempfile.mkdtemp(prefix="bam_typed_tele_")
    try:
        pm = FakePM()
        vr = video_recorder.VideoRecorderManager(
            pm, videos_dir=os.path.join(tmp, "vids"), config_path=os.path.join(tmp, "auto.json")
        )
        vr.ffmpeg = None
        vr.set_mode("p1s-str", "off")

        # Feed string-typed MQTT fields ("26.9", "60.5", "42", etc.) + invalid values into telemetry sampling
        pm.status = {
            "connected": True,
            "state": "RUNNING",
            "subtask_name": "Typed MQTT Print",
            "layer_num": "42",
            "total_layers": "120",
            "progress": "35.4",
            "speed_pct": "124",
            "active_slot": "A2",
            "stage_label": "Printing",
            "temperatures": {
                "nozzle": "219.8",
                "nozzle_target": "220",
                "bed": "60.5",
                "bed_target": "60",
                "chamber": "26.9",
            },
            "fans": {"part": "80.0", "aux": "30", "chamber": "invalid"},
            "ams_units": [{"temp": "26.9", "humidity_pct": "18.5"}],
        }
        vr.tick_printer(pm.printers[0])

        pm.status = dict(pm.status, layer_num="43.0", progress="36.0")
        vr.tick_printer(pm.printers[0])

        pm.status = dict(pm.status, state="FINISH", layer_num="120", progress="100")
        vr.tick_printer(pm.printers[0])
        time.sleep(0.15)

        hist = vr.list_history(printer_id="p1s-str")
        assert len(hist) == 1
        assert hist[0]["layer_num"] == 43
        assert hist[0]["total_layers"] == 120
        detail = vr.get_history_detail("p1s-str", hist[0]["clip_id"])
        samples = detail["telemetry"]["samples"]
        assert len(samples) == 2
        s0 = samples[0]
        assert s0["l"] == 42 and type(s0["l"]) is int
        assert s0["p"] == 35.4 and type(s0["p"]) is float
        assert s0["n"] == 219.8 and s0["nt"] == 220.0
        assert s0["b"] == 60.5 and s0["bt"] == 60.0
        assert s0["c"] == 26.9
        assert s0["at"] == 26.9 and s0["ah"] == 18.5
        assert s0["fp"] == 80.0 and s0["fa"] == 30.0
        assert "fc" not in s0  # invalid string cleanly dropped
        assert s0["sp"] == 124.0
        assert samples[1]["l"] == 43 and type(samples[1]["l"]) is int

        # Verify telemetry write errors are logged to stderr (throttled), never silently swallowed
        orig_append = vr._append_telemetry_line
        orig_stderr = sys.stderr
        buf = io.StringIO()
        try:
            def _boom(*_a, **_kw):
                raise RuntimeError("disk full simulated")
            vr._append_telemetry_line = _boom
            sys.stderr = buf
            pm.status = dict(pm.status, state="RUNNING", subtask_name="ErrTest")
            vr.tick_printer(pm.printers[0])
            vr.tick_printer(pm.printers[0])  # second immediate failure should be throttled
        finally:
            vr._append_telemetry_line = orig_append
            sys.stderr = orig_stderr
        err_out = buf.getvalue()
        assert "disk full simulated" in err_out
        assert err_out.count("disk full simulated") == 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("PASS test_typed_mqtt_telemetry_coercion_and_error_logging")


def test_auto_power_tick_printer_non_blocking_get_state_and_cancel():
    import threading
    import time

    entered_status = threading.Event()
    release_status = threading.Event()
    entered_final = threading.Event()
    release_final = threading.Event()
    power_off_calls = []

    class SlowPM:
        printers = [{"id": "p1", "name": "P1S", "smart_plug_id": 1, "gateway_url": "http://127.0.0.1:8010"}]
        by_id = {"p1": printers[0]}

        def __init__(self):
            self.status_calls = 0
            self.phase = "block_initial"

        def get_status(self, pr, include_plug=True):
            self.status_calls += 1
            if self.phase == "block_initial":
                entered_status.set()
                release_status.wait(timeout=5.0)
                return _mk_status("IDLE", noz=30.0)
            if self.phase == "final_block" and self.status_calls >= 2:
                entered_final.set()
                release_final.wait(timeout=5.0)
            return _mk_status("FINISH", noz=30.0)

        def get_plug_info(self, pr):
            return {"state": "ON", "reachable": True}

        def get_queue(self, pr):
            return []

        def set_plug(self, pr, on):
            power_off_calls.append(on)
            return {"ok": True}

    with tempfile.TemporaryDirectory() as td:
        cfg = os.path.join(td, "auto.json")
        pm = SlowPM()
        ap = auto_power.AutoPowerManager(pm, config_path=cfg)
        ap.configure("p1", {"enabled": True, "delay_min": 1})

        # 1. Slow read_status inside tick_printer MUST NOT block get_state() or configure(cancel_countdown)
        th = threading.Thread(target=ap.tick_printer, args=(pm.printers[0],), daemon=True)
        th.start()
        assert entered_status.wait(timeout=2.0)

        t0 = time.monotonic()
        st = ap.get_state("p1")
        cfg_res = ap.configure("p1", {"cancel_countdown": True})
        elapsed = time.monotonic() - t0
        assert elapsed < 0.3, f"get_state/configure stalled {elapsed:.2f}s behind slow tick_printer"
        assert st["enabled"] is True and cfg_res["armed"] is False

        release_status.set()
        th.join(timeout=2.0)

        # 2. Cancel arriving during final re-check prevents power_off from firing
        w = ap._watchers["p1"]
        w._arm("finish", "Print finished", time.monotonic() - 120.0, "PartA")
        pm.phase = "final_block"
        pm.status_calls = 0
        th2 = threading.Thread(target=ap.tick_printer, args=(pm.printers[0],), daemon=True)
        th2.start()
        assert entered_final.wait(timeout=2.0)

        ap.configure("p1", {"cancel_countdown": True})
        release_final.set()
        th2.join(timeout=2.0)
        assert not power_off_calls, "power_off fired despite cancel_countdown during final check"

        # 3. Increasing delay_min while final reads are in flight defers shutdown properly
        entered_final.clear()
        release_final.clear()
        ap.configure("p1", {"enabled": True, "delay_min": 1})
        w._arm("finish", "Print finished", time.monotonic() - 75.0, "PartB")
        pm.phase = "final_block"
        pm.status_calls = 0
        th3 = threading.Thread(target=ap.tick_printer, args=(pm.printers[0],), daemon=True)
        th3.start()
        assert entered_final.wait(timeout=2.0)

        ap.configure("p1", {"delay_min": 10})
        release_final.set()
        th3.join(timeout=2.0)
        assert not power_off_calls, "power_off fired despite increased delay_min during final check"
        assert ap.get_state("p1")["armed"] is True, "watcher should remain armed with extended delay"
    print("PASS test_auto_power_tick_printer_non_blocking_get_state_and_cancel")


def test_video_mode_defaults_to_hifps_and_honors_mode_field():
    from workspace import print_pipeline

    # Canonical `mode` string must be honored even when legacy boolean `hifps` is omitted
    assert print_pipeline.compute_video_mode({"mode": "hifps"}, True) == ("hifps", False)
    assert print_pipeline.compute_video_mode({"mode": "hifps_fail", "timelapse": True}, True) == ("hifps_fail", True)
    assert print_pipeline.compute_video_mode({"mode": "off"}, True) == ("off", False)
    assert print_pipeline.compute_video_mode({"mode": "hifps"}, False) == ("off", False)
    # Legacy boolean callers keep working
    assert print_pipeline.compute_video_mode({"hifps": True, "fail_only": False}, True) == ("hifps", False)
    assert print_pipeline.compute_video_mode({"hifps": True, "fail_only": True}, True) == ("hifps_fail", False)

    class FakePM:
        def __init__(self):
            self.printers = [{"id": "p1", "name": "P1S", "video_mode_file": "/tmp/fake.json"}]

        def get(self, pid):
            for p in self.printers:
                if p["id"] == pid:
                    return p
            raise KeyError(pid)

    with tempfile.TemporaryDirectory() as td:
        pm = FakePM()
        vr = video_recorder.VideoRecorderManager(pm, videos_dir=os.path.join(td, "vids"), config_path=os.path.join(td, "auto.json"))
        vr.ffmpeg = "/usr/bin/ffmpeg"
        vr._modes.clear()
        vr._load_modes()
        # Existing printer (even with video_mode_file) defaults to recording all prints ("hifps")
        assert vr.get_mode("p1") == "hifps"
        assert vr.get_status("p1")["mode"] == "hifps"
        # Dynamically added / runtime-discovered printer also defaults to "hifps" instead of "off"
        pm.printers.append({"id": "p2", "name": "P3C"})
        assert vr.get_mode("p2") == "hifps"
        assert vr.get_status("p2")["mode"] == "hifps"
        # Explicit "off" is respected and persisted
        vr.set_mode("p2", "off")
        assert vr.get_mode("p2") == "off"
    print("PASS test_video_mode_defaults_to_hifps_and_honors_mode_field")


def test_video_recorder_is_failure_clip_ready_dynamic_printer_and_load_modes_persistence():
    class FakePM:
        def __init__(self, plist):
            self.printers = list(plist)

        def get(self, pid):
            for p in self.printers:
                if p["id"] == pid:
                    return p
            raise KeyError(pid)

    with tempfile.TemporaryDirectory() as td:
        cfg = os.path.join(td, "automation.json")
        vdir = os.path.join(td, "vids")

        # 1. Dynamic printer (not in _modes at init) must NOT fall back to "off" in is_failure_clip_ready()
        pm = FakePM([{"id": "p1", "name": "P1S"}])
        vr = video_recorder.VideoRecorderManager(pm, videos_dir=vdir, config_path=cfg)
        vr.ffmpeg = "/usr/bin/ffmpeg"
        pm.printers.append({"id": "cloud-p3c", "name": "P3C"})
        assert "cloud-p3c" not in vr._modes
        assert vr.get_mode("cloud-p3c") == "hifps"
        # Recording (no clip yet) -> NOT ready
        vr._state["cloud-p3c"] = dict(vr._new_printer_state(), recording=True, rendering=False)
        assert vr.is_failure_clip_ready("cloud-p3c") is False
        # Rendering -> NOT ready
        vr._state["cloud-p3c"] = dict(vr._new_printer_state(), recording=False, rendering=True)
        assert vr.is_failure_clip_ready("cloud-p3c") is False
        # Render finished -> ready
        vr._state["cloud-p3c"] = dict(
            vr._new_printer_state(), recording=False, rendering=False, last_failure_clip_id="failure_20260101_000000"
        )
        assert vr.is_failure_clip_ready("cloud-p3c") is True

        # 2. _load_modes() preserves persisted "off" for printers not present at boot,
        #    and set_mode() on another printer must NOT wipe it from automation.json
        auto_power.update_automation_store("video_mode", {"p1": "hifps", "cloud-p3c": "off"}, path=cfg)
        pm_boot = FakePM([{"id": "p1", "name": "P1S"}])
        vr_boot = video_recorder.VideoRecorderManager(pm_boot, videos_dir=vdir, config_path=cfg)
        vr_boot.ffmpeg = "/usr/bin/ffmpeg"
        assert vr_boot.get_mode("cloud-p3c") == "off"
        vr_boot.set_mode("p1", "hifps_fail")
        persisted = auto_power._load_automation_store(cfg).get("video_mode") or {}
        assert persisted.get("cloud-p3c") == "off", f"expected cloud-p3c='off' preserved, got {persisted}"
        assert persisted.get("p1") == "hifps_fail"

        # Dynamic printer joining after boot sees its persisted "off" mode (and clip ready is True)
        pm_boot.printers.append({"id": "cloud-p3c", "name": "P3C"})
        assert vr_boot.get_mode("cloud-p3c") == "off"
        assert vr_boot.is_failure_clip_ready("cloud-p3c") is True

        # 3. set_mode() fails closed on None / empty / invalid strings instead of coercing to "off"
        for bad_mode in (None, "", "   ", "invalid_mode", 123):
            try:
                vr_boot.set_mode("p1", bad_mode)
                raise AssertionError(f"expected ValueError for mode={bad_mode!r}")
            except ValueError:
                pass
        assert vr_boot.get_mode("p1") == "hifps_fail"
    print("PASS test_video_recorder_is_failure_clip_ready_dynamic_printer_and_load_modes_persistence")


def test_auto_power_and_pipeline_ams_assist_alignment():
    from workspace import print_pipeline

    t = [0.0]
    w = auto_power.PrinterPowerWatcher("p1", policy={"enabled": True, "delay_min": 60}, clock=lambda: t[0])
    fired = []

    st = [_mk_status("RUNNING", noz=210.0)]
    w.step(lambda: st[0], lambda: {"state": "ON"}, lambda: [], lambda: fired.append(1))

    # RUNNING -> FINISH arms countdown
    t[0] = 10.0
    st[0] = _mk_status("FINISH", noz=45.0)
    w.step(lambda: st[0], lambda: {"state": "ON"}, lambda: [], lambda: fired.append(1))
    assert w.armed and w.armed["kind"] == "finish"

    # AMS Assist (raw 3 or 768 = 3<<8, with or without ams_scanning=False) must NOT disarm
    for assist_status in (
        dict(_mk_status("FINISH", noz=45.0), ams_status_main=3),
        dict(_mk_status("FINISH", noz=45.0), ams_status_main=768),
        dict(_mk_status("FINISH", noz=45.0), ams_status_main=768, ams_scanning=False),
    ):
        t[0] += 5.0
        st[0] = assist_status
        w.step(lambda: st[0], lambda: {"state": "ON"}, lambda: [], lambda: fired.append(1))
        assert w.armed is not None, f"AMS Assist status {assist_status} must NOT disarm auto_power"

    # Explicit ams_scanning=True MUST disarm
    t[0] += 5.0
    st[0] = dict(_mk_status("FINISH", noz=45.0), ams_status_main=512, ams_scanning=True)
    w.step(lambda: st[0], lambda: {"state": "ON"}, lambda: [], lambda: fired.append(1))
    assert w.armed is None, "ams_scanning=True must disarm auto_power"

    # Re-arm and confirm raw RFID scan (512 without ams_scanning key) also disarms
    t[0] += 10.0
    st[0] = _mk_status("RUNNING", noz=210.0)
    w.step(lambda: st[0], lambda: {"state": "ON"}, lambda: [], lambda: fired.append(1))
    t[0] += 10.0
    st[0] = _mk_status("FINISH", noz=45.0)
    w.step(lambda: st[0], lambda: {"state": "ON"}, lambda: [], lambda: fired.append(1))
    assert w.armed is not None
    t[0] += 5.0
    st[0] = dict(_mk_status("FINISH", noz=45.0), ams_status_main=512)
    w.step(lambda: st[0], lambda: {"state": "ON"}, lambda: [], lambda: fired.append(1))
    assert w.armed is None, "raw ams_status_main=512 (RFID scan) must disarm auto_power"

    # print_pipeline._is_ams_busy agrees on raw Assist vs RFID scan
    assert print_pipeline._is_ams_busy({"connected": True, "ams_status_main": 0}) is False
    assert print_pipeline._is_ams_busy({"connected": True, "ams_status_main": 3}) is False
    assert print_pipeline._is_ams_busy({"connected": True, "ams_status_main": 768}) is False
    assert print_pipeline._is_ams_busy({"connected": True, "ams_status_main": 256}) is True
    assert print_pipeline._is_ams_busy({"connected": True, "ams_status_main": 512}) is True
    assert print_pipeline._is_ams_busy({"connected": True, "ams_status_main": 768, "ams_scanning": False}) is False
    assert print_pipeline._is_ams_busy({"connected": True, "ams_status_main": 0, "ams_scanning": True}) is True
    print("PASS test_auto_power_and_pipeline_ams_assist_alignment")


def test_ams_override_http_blocks_busy_orchestrator_and_cold_or_stale_cache():
    """Kill M5: POST /api/printers/<id>/ams/override refuses busy states, active orchestrator jobs,
    cold/stale caches, and live status exceptions with HTTP 409 and zero writes/syncs."""
    import json
    import threading
    import time
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer
    from workspace import filaments, http_routes, print_pipeline, printers

    with tempfile.TemporaryDirectory() as td:
        ov_path = os.path.join(td, "ams_overrides.json")
        prev_env = os.environ.get("BAM_AMS_OVERRIDES")
        os.environ["BAM_AMS_OVERRIDES"] = ov_path
        try:
            sync_calls = []
            live_calls = []
            live_status = [{"connected": True, "state": "IDLE", "busy": False}]
            raise_on_status = [False]
            active_job = [None]

            pm = printers.PrinterManager(
                printers=[{"id": "p1", "name": "P1S", "model": "P1S"}],
                ams_cache_path=os.path.join(td, "ams_cache.json"),
            )

            def _fake_get_status(pr, include_plug=True, overrides=None):
                live_calls.append((pr["id"], include_plug))
                if raise_on_status[0]:
                    raise RuntimeError("transient mqtt error")
                return dict(live_status[0])

            def _fake_ams_set(pr, slot, color_hex=None, vendor=None, preset=None):
                sync_calls.append((pr["id"], slot, color_hex, preset))
                return {"ok": True}

            pm.get_status = _fake_get_status
            pm.ams_set_best_effort = _fake_ams_set

            class _FakeOrch:
                def get_job(self, pid):
                    return dict(active_job[0]) if active_job[0] else None

            class _FakeHub:
                printer_mgr = pm
                orchestrator = _FakeOrch()

            srv = ThreadingHTTPServer(("127.0.0.1", 0), http_routes.make_handler(_FakeHub()))
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()

            def _post_override(payload):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/printers/p1/ams/override",
                    data=json.dumps(payload).encode("utf-8"),
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode("utf-8"))

            body = {
                "slot": "A1",
                "material": "PLA",
                "color_hex": "#FF0000",
                "profile_name": "Bambu PLA Basic",
                "sync_printer": True,
                "is_rfid": False,
            }
            try:
                # 1. Cold cache (empty _last_status -> get_status_cached would return CHECKING/busy=False)
                #    MUST still query live get_status and block all BUSY_STATES with HTTP 409!
                for bstate in ("RUNNING", "PAUSE", "PREPARE", "SLICING"):
                    pm._last_status.clear()
                    live_calls.clear()
                    live_status[0] = {"connected": True, "state": bstate, "busy": True}
                    code, data = _post_override(body)
                    assert code == 409, f"expected 409 for cold-cache {bstate}, got {code}: {data}"
                    assert len(live_calls) == 1 and live_calls[0] == ("p1", False)
                    assert not os.path.exists(ov_path), f"ams_overrides.json must not be written during {bstate}"
                    assert not sync_calls, f"ams_set_best_effort must not be called during {bstate}"

                # 2. Stale IDLE cache while live printer is RUNNING -> MUST query live get_status and return 409
                pm._last_status["p1"] = (time.time() - 60.0, {"connected": True, "state": "IDLE", "busy": False})
                live_calls.clear()
                live_status[0] = {"connected": True, "state": "RUNNING", "busy": True}
                code, data = _post_override(body)
                assert code == 409, f"expected 409 for stale IDLE cache, got {code}: {data}"
                assert len(live_calls) == 1
                assert not os.path.exists(ov_path)
                assert not sync_calls

                # 3. Active orchestrator jobs (booting/slicing/verifying_ams/preheating/sending/printing)
                #    block with 409 even when printer live status is IDLE
                live_status[0] = {"connected": True, "state": "IDLE", "busy": False}
                for jstate in sorted(print_pipeline.NON_TERMINAL_STATES | {"printing"}):
                    active_job[0] = {"job_id": "j1", "printer_id": "p1", "state": jstate}
                    live_calls.clear()
                    code, data = _post_override(body)
                    assert code == 409, f"expected 409 for orchestrator state {jstate}, got {code}: {data}"
                    assert not live_calls, "orchestrator busy check should fail fast before polling printer"
                    assert not os.path.exists(ov_path)
                    assert not sync_calls
                active_job[0] = None

                # 4. Live get_status raising fails closed with 409
                raise_on_status[0] = True
                code, data = _post_override(body)
                assert code == 409, f"expected 409 on get_status exception, got {code}: {data}"
                assert not os.path.exists(ov_path)
                assert not sync_calls
                raise_on_status[0] = False

                # 5. Concurrent start_print registering during get_status() is caught by post-status recheck -> 409
                def _racing_get_status(pr, include_plug=True, overrides=None):
                    live_calls.append((pr["id"], include_plug))
                    active_job[0] = {"job_id": "j-race", "printer_id": "p1", "state": "booting"}
                    return {"connected": True, "state": "IDLE", "busy": False}

                pm.get_status = _racing_get_status
                code, data = _post_override(body)
                assert code == 409, f"expected 409 on concurrent orchestrator race, got {code}: {data}"
                assert not os.path.exists(ov_path)
                assert not sync_calls
                active_job[0] = None
                pm.get_status = _fake_get_status

                # 6. Offline printer (clean OFFLINE dict, no active job) succeeds with 200
                live_status[0] = {"connected": False, "state": "OFFLINE", "busy": False}
                code, data = _post_override(body)
                assert code == 200 and data.get("ok") is True, f"expected 200 when OFFLINE, got {code}: {data}"
                assert os.path.isfile(ov_path)
                assert filaments.load_ams_overrides(ov_path)["p1"]["A1"]["color_hex"] == "#FF0000"
                assert len(sync_calls) == 1

                # 7. Real PrinterManager.get_status transport error (swallowed into gateway_error):
                #    - without plug OFF -> MUST fail closed with 409 and zero writes
                #    - with smart plug positively OFF -> MUST allow offline edit with 200
                os.remove(ov_path)
                real_sync_calls = []

                class _FailingGatewayHttp:
                    def __init__(self, plug_state=None):
                        self.plug_state = plug_state

                    def request_json(self, method, url, body=None, timeout=15.0):
                        if "/smart-plugs/" in url and url.endswith("/status"):
                            if self.plug_state is None:
                                raise printers.AdapterError("plug unreachable")
                            return 200, {"state": self.plug_state, "reachable": True}
                        raise printers.AdapterError("gateway timeout")

                http_fail = _FailingGatewayHttp(plug_state="ON")
                pm_real = printers.PrinterManager(
                    printers=[
                        {
                            "id": "p-gw-on",
                            "name": "P1S GW",
                            "model": "P1S",
                            "gateway_url": "http://127.0.0.1:19999",
                            "printer_num": 1,
                            "smart_plug_id": 1,
                        },
                        {
                            "id": "p-gw-noplug",
                            "name": "X1C GW",
                            "model": "X1C",
                            "gateway_url": "http://127.0.0.1:19999",
                            "printer_num": 2,
                            "smart_plug_id": None,
                        },
                    ],
                    http_client=http_fail,
                    ams_cache_path=os.path.join(td, "ams_cache_real.json"),
                )
                pm_real.ams_set_best_effort = lambda pr, slot, **kw: (real_sync_calls.append((pr["id"], slot)), {"ok": True})[1]

                class _RealHub:
                    printer_mgr = pm_real
                    orchestrator = _FakeOrch()

                srv_real = ThreadingHTTPServer(("127.0.0.1", 0), http_routes.make_handler(_RealHub()))
                port_real = srv_real.server_address[1]
                th_real = threading.Thread(target=srv_real.serve_forever, daemon=True)
                th_real.start()
                try:
                    def _post_real(pid, payload):
                        req = urllib.request.Request(
                            f"http://127.0.0.1:{port_real}/api/printers/{pid}/ams/override",
                            data=json.dumps(payload).encode("utf-8"),
                            method="POST",
                            headers={"Content-Type": "application/json"},
                        )
                        try:
                            with urllib.request.urlopen(req, timeout=5) as resp:
                                return resp.status, json.loads(resp.read().decode("utf-8"))
                        except urllib.error.HTTPError as e:
                            return e.code, json.loads(e.read().decode("utf-8"))

                    # 7a. Gateway timeout on printer without smart plug -> 409, zero writes
                    c1, d1 = _post_real("p-gw-noplug", body)
                    assert c1 == 409, f"expected 409 on gateway_error without plug, got {c1}: {d1}"
                    assert not os.path.exists(ov_path)
                    assert not real_sync_calls

                    # 7b. Gateway timeout on printer with smart plug ON -> 409, zero writes
                    c2, d2 = _post_real("p-gw-on", body)
                    assert c2 == 409, f"expected 409 on gateway_error with plug ON, got {c2}: {d2}"
                    assert not os.path.exists(ov_path)
                    assert not real_sync_calls

                    # 7c. Gateway timeout when smart plug is positively OFF -> 200 (offline edit allowed)
                    http_fail.plug_state = "OFF"
                    c3, d3 = _post_real("p-gw-on", body)
                    assert c3 == 200 and d3.get("ok") is True, f"expected 200 when plug_state==OFF, got {c3}: {d3}"
                    assert os.path.isfile(ov_path)
                    assert filaments.load_ams_overrides(ov_path)["p-gw-on"]["A1"]["color_hex"] == "#FF0000"
                    assert len(real_sync_calls) == 1
                finally:
                    srv_real.shutdown()
                    srv_real.server_close()

                # 8. gui/device.py ams_set refuses when cloud.read() reports busy OR when cloud is None & icon_state != idle
                from gui import bsapp, cloud as gui_cloud, device as gui_device
                d = gui_device.Device.__new__(gui_device.Device)
                opened_dialog = []
                d._open_slot_dialog = lambda slot: opened_dialog.append(slot)
                d.show_device_tab = lambda: None
                d.icon_state = lambda: "running"
                orig_cloud_read = gui_cloud.read
                try:
                    gui_cloud.read = lambda: {"state": "RUNNING"}
                    try:
                        d.ams_set("A1", colour="FF0000", dry_run=True)
                        raise AssertionError("expected GuiError during RUNNING print")
                    except bsapp.GuiError as e:
                        assert e.exit_code == 4
                    assert not opened_dialog, "ams_set must fail before opening slot dialog"

                    gui_cloud.read = lambda: None
                    try:
                        d.ams_set("A1", colour="FF0000", dry_run=True)
                        raise AssertionError("expected GuiError when cloud is None and icon_state is running")
                    except bsapp.GuiError as e:
                        assert e.exit_code == 4
                    assert not opened_dialog, "ams_set must fail before opening slot dialog on icon_state != idle"
                finally:
                    gui_cloud.read = orig_cloud_read
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            if prev_env is None:
                os.environ.pop("BAM_AMS_OVERRIDES", None)
            else:
                os.environ["BAM_AMS_OVERRIDES"] = prev_env
    print("PASS test_ams_override_http_blocks_busy_orchestrator_and_cold_or_stale_cache")


def test_hub_start_print_preserves_video_mode_and_records_job_mode():
    """Kill M6 + P2 video_mode: start_print_job with options.video={'timelapse': False} (no mode key)
    preserves 'hifps' in video_mgr AND sets job['video_mode'] == 'hifps' on printers without video_mode_file."""
    import zipfile
    from workspace import print_pipeline, printers, server as ws_server

    with tempfile.TemporaryDirectory() as td:
        f3mf = os.path.join(td, "sample.3mf")
        root_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
            '<resources><object id="1" type="model"><mesh>'
            '<vertices>'
            '<vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/><vertex x="10" y="10" z="0"/>'
            '<vertex x="0" y="0" z="10"/>'
            '</vertices>'
            '<triangles><triangle v1="0" v2="1" v3="2"/><triangle v1="0" v2="1" v3="3"/></triangles>'
            '</mesh></object></resources>'
            '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 50 50 0"/></build></model>'
        )
        with zipfile.ZipFile(f3mf, "w") as z:
            z.writestr("3D/3dmodel.model", root_xml)

        pm = printers.PrinterManager(
            printers=[{
                "id": "cloud-p3c",
                "name": "P3C",
                "model": "P3C",
                "video_mode_file": None,
                "capabilities": {"ams": True, "flow_calibration": False, "preheat_soak": True, "max_bed_temp_c": 110},
            }],
            ams_cache_path=os.path.join(td, "ams_cache.json"),
        )
        vr = video_recorder.VideoRecorderManager(
            pm, videos_dir=os.path.join(td, "vids"), config_path=os.path.join(td, "auto.json")
        )
        vr.ffmpeg = "/usr/bin/ffmpeg"
        vr.set_mode("cloud-p3c", "hifps")

        orch = print_pipeline.PrintOrchestrator(
            pm,
            slice_runner=lambda req, cb: {"file": f3mf, "summary": {"blocking_errors": [], "warnings": []}},
        )
        # Prevent background worker thread from running network I/O during this synchronous start_print test
        orch._run_job = lambda *a, **kw: None

        hub = ws_server.WorkspaceHub()
        hub.printer_mgr = pm
        hub.video_mgr = vr
        hub.orchestrator = orch
        hub.open_file(f3mf)

        res = hub.start_print_job({
            "printer_id": "cloud-p3c",
            "mapping": [{"model_idx": 0, "slot": "A1", "expected_material": "PLA"}],
            "options": {"video": {"timelapse": False}},
            "dry_run": True,
        })
        job = res["job"]
        assert vr.get_mode("cloud-p3c") == "hifps", f"expected video_mgr mode preserved as 'hifps', got {vr.get_mode('cloud-p3c')!r}"
        assert job["video_mode"] == "hifps", f"expected job['video_mode']=='hifps' without video_mode_file, got {job['video_mode']!r}"
        assert job["timelapse"] is False
    print("PASS test_hub_start_print_preserves_video_mode_and_records_job_mode")


def test_history_slice3d_capture_prune_and_http_serving():
    import gzip
    import threading
    import time
    import urllib.request
    from http.server import ThreadingHTTPServer
    from workspace import http_routes, server as ws_server

    raw_s3d = b"S3D5" + (b"\x01\x02\x03\x04" * 256)

    class FakePM:
        printers = [{"id": "p3c", "name": "P3C", "bed_mm": [256, 256, 256], "plate_family": "corexy_256"}]
        def __init__(self):
            self.status = {}
        def get(self, pid):
            return self.printers[0]
        def get_status(self, pr, include_plug=False):
            return self.status
        def fetch_camera_snapshot(self, pr):
            return (None, None)
        def list_public(self):
            return list(self.printers)

    with tempfile.TemporaryDirectory(prefix="bam_s3d_hist_") as td:
        pm = FakePM()
        lock_free = []
        vr_box = [None]

        def provider(pid):
            acq = vr_box[0]._lock.acquire(blocking=False)
            if acq:
                vr_box[0]._lock.release()
            lock_free.append(acq)
            return {
                "blob": raw_s3d,
                "bed_type": "Textured PEI Plate",
                "bed_mm": [256, 256, 256],
                "plate_family": "corexy_256",
            }

        vr = video_recorder.VideoRecorderManager(
            pm,
            videos_dir=os.path.join(td, "vids"),
            config_path=os.path.join(td, "auto.json"),
            slice3d_provider=provider,
        )
        vr_box[0] = vr
        vr.ffmpeg = None
        vr.set_mode("p3c", "off")

        pm.status = {
            "connected": True, "state": "RUNNING", "subtask_name": "Plate 1.gcode_Fluted_Dispenser.3mf",
            "layer_num": 1, "total_layers": 100, "progress": 1,
            "temperatures": {"nozzle": 220.0, "bed": 55.0},
            "fans": {"part": 50.0},
        }
        vr.tick_printer(pm.printers[0])
        assert vr.wait_slice3d_idle("p3c", timeout_s=3.0)
        assert lock_free == [True], f"slice3d_provider must run outside _lock, got {lock_free}"

        pm.status = dict(pm.status, layer_num=100, progress=100)
        vr.tick_printer(pm.printers[0])
        pm.status = dict(pm.status, state="FINISH")
        vr.tick_printer(pm.printers[0])
        time.sleep(0.15)

        hist = vr.list_history()
        assert len(hist) == 1
        item = hist[0]
        assert item["has_slice3d"] is True
        assert item["slice3d_url"] == f"/api/history/p3c/{item['clip_id']}/slice3d"
        assert item["bed_type"] == "Textured PEI Plate"
        assert item["bed_mm"] == [256, 256, 256]
        assert vr.resolve_slice3d_path("p3c", item["clip_id"]) is not None
        assert vr.resolve_slice3d_path("p3c", "../../etc/passwd") is None

        # Verify HTTP serving both gzip and identity
        hub = ws_server.WorkspaceHub()
        hub.printer_mgr = pm
        hub.video_mgr = vr
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), http_routes.make_handler(hub))
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{port}{item['slice3d_url']}"
            req_gz = urllib.request.Request(url, headers={"Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req_gz, timeout=5) as resp:
                assert resp.status == 200
                assert resp.headers.get("Content-Encoding") == "gzip"
                assert gzip.decompress(resp.read()) == raw_s3d

            req_id = urllib.request.Request(url, headers={"Accept-Encoding": "identity"})
            with urllib.request.urlopen(req_id, timeout=5) as resp:
                assert resp.status == 200
                assert resp.headers.get("Content-Encoding") is None
                assert resp.read() == raw_s3d
        finally:
            httpd.shutdown()
            httpd.server_close()

        # Verify _capture_history_slice3d rejects the unmatched 'active_plate' workspace fallback
        hub._resolve_active_print_source = lambda _pr, _st, _job: {
            "gcode_path": os.path.join(td, "fake.gcode"),
            "mesh_path": None,
            "plate_num": 1,
            "name": "Unrelated Plate",
            "source": "active_plate",
            "plate_id": "pl_1",
        }
        assert hub._capture_history_slice3d("p3c") is None, "_capture_history_slice3d must reject active_plate fallback"

        # Verify pruning deletes .slice3d.gz along with history metadata
        s3d_file = vr.resolve_slice3d_path("p3c", item["clip_id"])
        assert os.path.isfile(s3d_file)
        vr._prune_old("p3c", keep_print=0, keep_failure=0, keep_history=0)
        assert not os.path.exists(s3d_file)
    print("PASS test_history_slice3d_capture_prune_and_http_serving")


def test_real_ffmpeg_virtual_printer_camera_to_http_206_range_mp4():
    """Phase 0 E2E: Real VirtualBambuPrinter (:6000 TLS JPEG) -> VideoRecorderManager + real ffmpeg -> HTTP 206 Range MP4."""
    import asyncio
    import json
    import pathlib
    import shutil
    import subprocess
    import threading
    import time
    import urllib.request
    from http.server import ThreadingHTTPServer
    from sim import virtual_printer as vp
    from workspace import http_routes, printers, server as ws_server

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        print("SKIP test_real_ffmpeg_virtual_printer_camera_to_http_206_range_mp4 (ffmpeg not in PATH)")
        return

    with tempfile.TemporaryDirectory(prefix="bam_real_mp4_e2e_") as td:
        td_p = pathlib.Path(td)
        vstate = vp.VirtualPrinterState(model="P1S", ams_preset="ams_1", access_code="11223344")
        _, crt, key = vp.ensure_sim_certs(td_p / "certs", vstate.serial)

        ready = threading.Event()
        stop_ev = threading.Event()
        ports_box = {}
        printer_box = [None]
        err_box = []

        def _run_vp():
            async def _main():
                printer = vp.VirtualBambuPrinter(
                    vstate, crt, key, bind_ip="127.0.0.1",
                    mqtt_port=0, bind_plain_port=None, bind_tls_port=None,
                    ftps_port=None, camera_tls_port=0, camera_fps=12.0,
                    enable_ssdp=False, upload_dir=td_p / "uploads",
                )
                await printer.start()
                printer_box[0] = printer
                ports_box.update(printer.actual_ports)
                ready.set()
                while not stop_ev.is_set():
                    await asyncio.sleep(0.05)
                await printer.stop()

            try:
                asyncio.run(_main())
            except Exception as exc:
                err_box.append(exc)
                ready.set()

        vp_thread = threading.Thread(target=_run_vp, daemon=True)
        vp_thread.start()
        assert ready.wait(timeout=10.0), "VirtualBambuPrinter failed to start"
        assert not err_box, f"VirtualBambuPrinter error: {err_box[0]}"

        pr = {
            "id": "p1s-mp4-e2e",
            "name": "P1S MP4 E2E",
            "model": "P1S",
            "ip": "127.0.0.1",
            "serial": vstate.serial,
            "access_code": "11223344",
            "mqtt_port": ports_box["mqtt"],
            "camera_port": ports_box["camera_tls"],
            "gateway_url": "",
            "bsgui_url": "",
        }
        pm = printers.PrinterManager(printers=[pr], ams_cache_path=os.path.join(td, "ams.json"))
        vr = video_recorder.VideoRecorderManager(
            pm,
            videos_dir=os.path.join(td, "videos"),
            config_path=os.path.join(td, "automation.json"),
        )
        vr.ffmpeg = ffmpeg_bin
        vr.set_mode(pr["id"], "hifps")
        httpd = None
        try:
            # Wait for MQTT connection & enter RUNNING print state
            vstate.gcode_state = "RUNNING"
            vstate.subtask_name = "RangeCheckPrint.gcode"
            vstate.layer_num = 1
            vstate.total_layer_num = 5
            vstate.mc_percent = 20

            connected_deadline = time.monotonic() + 8.0
            while time.monotonic() < connected_deadline:
                st_live = pm.get_status(pr, include_plug=False)
                if st_live.get("connected") and str(st_live.get("state") or "").upper() == "RUNNING":
                    break
                time.sleep(0.1)
            else:
                raise AssertionError("Direct LAN MQTT client did not observe RUNNING state from VirtualBambuPrinter")

            # Tick printer across distinct 1s camera timestamps so real :6000 TLS JPEG frames land in the ring buffer
            frame_deadline = time.monotonic() + 6.0
            tick_i = 0
            while time.monotonic() < frame_deadline:
                vstate.layer_num = min(5, tick_i + 1)
                vstate.mc_percent = min(100, (tick_i + 1) * 16)
                vr.tick_printer(pr)
                tick_i += 1
                if vr.get_status(pr["id"])["frame_count"] >= 3:
                    break
                time.sleep(0.35)

            st_rec = vr.get_status(pr["id"])
            assert st_rec["frame_count"] >= 2, f"Expected >=2 captured TLS JPEG frames, got {st_rec}"

            # Transition to FINISH & broadcast push_status over MQTT -> triggers real ffmpeg MP4 render
            vstate.gcode_state = "FINISH"
            asyncio.run_coroutine_threadsafe(
                printer_box[0].broadcast_status(), printer_box[0]._loop
            ).result(timeout=3.0)
            finish_deadline = time.monotonic() + 5.0
            while time.monotonic() < finish_deadline:
                st_live = pm.get_status(pr, include_plug=False)
                if str(st_live.get("state") or "").upper() == "FINISH":
                    break
                time.sleep(0.05)
            else:
                raise AssertionError(f"LAN MQTT client did not observe FINISH state: {pm.get_status(pr, include_plug=False)}")
            vr.tick_printer(pr)

            # Wait for async ffmpeg render to finish and publish clip
            clip = None
            render_deadline = time.monotonic() + 20.0
            while time.monotonic() < render_deadline:
                clips = vr.list_clips(pr["id"], limit=5)
                if clips and clips[0].get("url"):
                    clip = clips[0]
                    break
                time.sleep(0.15)
            assert clip is not None, f"ffmpeg clip did not appear in list_clips; status={vr.get_status(pr['id'])}"

            mp4_path = vr.resolve_clip_path(pr["id"], clip["clip_id"])
            assert mp4_path and os.path.isfile(mp4_path), f"MP4 file missing: {mp4_path}"
            mp4_bytes = pathlib.Path(mp4_path).read_bytes()
            assert len(mp4_bytes) > 1024, f"MP4 unexpectedly small: {len(mp4_bytes)} bytes"
            assert b"ftyp" in mp4_bytes[:32], f"MP4 missing ISO-BMFF ftyp header: {mp4_bytes[:32]!r}"

            ffprobe_bin = shutil.which("ffprobe")
            if ffprobe_bin:
                prb = subprocess.run(
                    [ffprobe_bin, "-v", "error", "-select_streams", "v:0",
                     "-show_entries", "stream=codec_name,width,height", "-of", "json", mp4_path],
                    capture_output=True, text=True, timeout=10,
                )
                assert prb.returncode == 0, f"ffprobe failed: {prb.stderr}"
                streams = json.loads(prb.stdout).get("streams") or []
                assert len(streams) == 1 and streams[0].get("codec_name") == "h264", f"unexpected ffprobe streams: {streams}"

            # Serve MP4 via real Workspace HTTP handler and verify HTTP 206 Partial Content + Accept-Ranges
            hub = ws_server.WorkspaceHub()
            hub.printer_mgr = pm
            hub.video_mgr = vr
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), http_routes.make_handler(hub))
            port = httpd.server_address[1]
            threading.Thread(target=httpd.serve_forever, daemon=True).start()

            url = f"http://127.0.0.1:{port}{clip['url']}"
            req = urllib.request.Request(url, headers={"Range": "bytes=0-1023"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 206, f"Expected HTTP 206, got {resp.status}"
                assert resp.headers.get("Accept-Ranges") == "bytes"
                assert resp.headers.get("Content-Range") == f"bytes 0-1023/{len(mp4_bytes)}"
                chunk = resp.read()
                assert len(chunk) == 1024
                assert chunk == mp4_bytes[:1024]
        finally:
            if httpd is not None:
                httpd.shutdown()
                httpd.server_close()
            pm.close()
            stop_ev.set()
            vp_thread.join(timeout=5.0)
    print("PASS test_real_ffmpeg_virtual_printer_camera_to_http_206_range_mp4")


def test_resolve_active_print_source_uses_source_file_gcode_when_working_mesh_only():
    import zipfile
    from workspace import server as ws_server

    with tempfile.TemporaryDirectory(prefix="bam_src_gcode_") as td:
        working_3mf = os.path.join(td, "working.3mf")
        source_g3mf = os.path.join(td, "fluted_dispenser_84mm.gcode.3mf")
        with zipfile.ZipFile(working_3mf, "w") as z:
            z.writestr("3D/Objects/object_1.model", "<model><resources><object id='1'><mesh/></object></resources></model>")
        with zipfile.ZipFile(source_g3mf, "w") as z:
            z.writestr("Metadata/plate_1.gcode", "; layer 1\nG1 X10 Y10 E1\n")
            z.writestr("3D/Objects/object_1.model", "<model><resources><object id='1'><mesh/></object></resources></model>")

        hub = ws_server.WorkspaceHub()
        hub.plates = [{
            "id": "pl_84mm",
            "name": "Fluted Dispenser - Option A (84mm)",
            "file": working_3mf,
            "source_file": source_g3mf,
            "plate_num": 1,
            "has_gcode": False,
        }]
        src = hub._resolve_active_print_source(
            {"id": "p3c"},
            {"subtask_name": "Plate 1.gcode_Fluted Dispenser - Option A (84mm)"},
            None,
        )
        assert src is not None and src["source"] == "workspace", f"unexpected src: {src}"
        assert src["gcode_path"] == source_g3mf, f"expected source_file gcode path, got {src}"
        assert src["mesh_path"] == working_3mf, f"expected working mesh path, got {src}"
    print("PASS test_resolve_active_print_source_uses_source_file_gcode_when_working_mesh_only")


if __name__ == "__main__":
    test_auto_power_finish_holds_for_dry_and_hot_nozzle()
    test_auto_power_never_fires_on_user_cancel_and_waits_for_clip()
    test_video_recorder_dedup_and_clip_safety()
    test_gcode_bed_type_verification()
    test_history_telemetry_capture_and_detail()
    test_shared_automation_lock_poster_lock_and_unlocked_camera_io()
    test_typed_mqtt_telemetry_coercion_and_error_logging()
    test_auto_power_tick_printer_non_blocking_get_state_and_cancel()
    test_video_mode_defaults_to_hifps_and_honors_mode_field()
    test_video_recorder_is_failure_clip_ready_dynamic_printer_and_load_modes_persistence()
    test_auto_power_and_pipeline_ams_assist_alignment()
    test_ams_override_http_blocks_busy_orchestrator_and_cold_or_stale_cache()
    test_hub_start_print_preserves_video_mode_and_records_job_mode()
    test_history_slice3d_capture_prune_and_http_serving()
    test_resolve_active_print_source_uses_source_file_gcode_when_working_mesh_only()
    test_real_ffmpeg_virtual_printer_camera_to_http_206_range_mp4()
