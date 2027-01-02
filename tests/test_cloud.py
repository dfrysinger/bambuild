"""cloud/bambu_cloud.py: MQTT packet encoding and report-delta merging. No network."""
import io
import json
import os
import socket
import subprocess
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from cloud import bambu_cloud as bc  # noqa: E402
from cloud import camera  # noqa: E402
from cloud import status_store  # noqa: E402
from gui import cloud as gui_cloud  # noqa: E402
from gui import server as gui_server  # noqa: E402


def test_packets_encode_lengths():
    c = bc.pkt_connect("id", "u_1", "tok")
    assert c[0] == 0x10 and c[1] == len(c) - 2
    assert c[2:8] == b"\x00\x04MQTT" and c[8] == 4 and c[9] == 0xC2
    s = bc.pkt_subscribe(1, "device/X/report")
    assert s[0] == 0x82 and s[1] == len(s) - 2 and s[-1] == 0
    assert bc._len(321) == bytes([0xC1, 0x02])


def test_publish_roundtrip():
    a, b = socket.socketpair()
    a.sendall(bc.pkt_publish("device/X/report", b'{"print": {"layer_num": 3}}'))
    typ, flags, body = bc.read_packet(b)
    topic, payload = bc.parse_publish(flags, body)
    assert typ == 3 and topic == "device/X/report" and json.loads(payload)["print"]["layer_num"] == 3


def test_merge_keeps_fields_and_merges_trays_by_id():
    st = {"layer_num": 7, "subtask_name": "plate",
          "ams": {"ams": [{"id": "0", "tray": [{"id": "0", "remain": 62}, {"id": "2", "remain": 70, "tray_color": "40A4ADFF"}]}]}}
    bc.merge(st, {"layer_num": 8, "ams": {"ams": [{"id": "0", "tray": [{"id": "2", "remain": 50}]}]}})
    t = st["ams"]["ams"][0]["tray"]
    assert st["layer_num"] == 8 and st["subtask_name"] == "plate"
    assert t[1]["remain"] == 50 and t[1]["tray_color"] == "40A4ADFF" and t[0]["remain"] == 62


def test_consume_pushall_trigger(tmp_path):
    trig = tmp_path / "want-pushall"
    assert bc.consume_pushall_trigger(100.0, 90.0, str(trig)) is False
    trig.write_text("100.0")
    assert bc.consume_pushall_trigger(100.0, 99.0, str(trig), min_gap=2.0) is False
    assert trig.exists()
    assert bc.consume_pushall_trigger(102.0, 99.0, str(trig), min_gap=2.0) is True
    assert not trig.exists()


def test_bambu_cloud_status_env_honored_consistently(tmp_path, monkeypatch):
    status_path = tmp_path / "custom-dir" / "cloud-status.json"
    monkeypatch.setenv("BAMBU_CLOUD_STATUS", str(status_path))

    assert status_store.status_file() == str(status_path)
    assert status_store.pushall_trigger_file() == str(tmp_path / "custom-dir" / "want-pushall")

    # bambu_cloud.write_status honors BAMBU_CLOUD_STATUS
    bc.write_status({
        "connected": True,
        "at": time.time(),
        "print": {"gcode_state": "RUNNING", "layer_num": 5, "total_layer_num": 20},
    })
    assert status_path.is_file()

    # gui.cloud.read & request_refresh honor BAMBU_CLOUD_STATUS
    rep = gui_cloud.read()
    assert rep is not None and rep["state"] == "RUNNING" and rep["layer_num"] == 5
    gui_cloud.request_refresh()
    trig = tmp_path / "custom-dir" / "want-pushall"
    assert trig.is_file()
    assert bc.consume_pushall_trigger(time.time() + 10.0, 0.0) is True
    assert not trig.exists()


def test_bambu_cloud_token_env_honored_by_camera(tmp_path, monkeypatch):
    tok_path = tmp_path / "custom-token.json"
    tok_path.write_text(json.dumps({"access_token": "tok_test", "dev_id": "DEV123"}))
    monkeypatch.setenv("BAMBU_CLOUD_TOKEN", str(tok_path))
    monkeypatch.setattr(camera, "_code", None)
    monkeypatch.setattr(camera, "_codes_by_dev", {})
    seen = []

    def fake_api(method, path, body=None, token=None, base=bc.API):
        seen.append((method, path, token))
        return 200, {"devices": [{"dev_id": "DEV123", "dev_access_code": "12345678"}]}, {}

    monkeypatch.setattr(camera.bambu_cloud, "api", fake_api)
    assert camera.access_code(refresh=True) == "12345678"
    assert seen == [("GET", "/v1/iot-service/api/user/bind", "tok_test")]


def test_gui_server_log_writes_to_stderr_only(monkeypatch):
    out_buf, err_buf = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_buf)
    monkeypatch.setattr(sys, "stderr", err_buf)
    gui_server.log("action", "light", "ok")
    assert out_buf.getvalue() == ""
    assert "action light ok" in err_buf.getvalue()


def test_agentctl_bad_workspace_args_return_json_exit_64():
    agentctl = os.path.join(REPO, "agentctl")
    bad_cases = [
        ["workspace", "point", "--pin", "not-a-coord"],
        ["workspace", "point", "--pin", "10"],
        ["workspace", "point", "--camera-pos", "1,2"],
        ["workspace", "point", "--camera-target", "a,b,c"],
        ["workspace", "palette", "--apply", "{bad json"],
    ]
    for argv in bad_cases:
        p = subprocess.run([sys.executable, agentctl] + argv, capture_output=True, text=True)
        assert p.returncode == 64, "argv=%r rc=%d stdout=%r stderr=%r" % (argv, p.returncode, p.stdout, p.stderr)
        assert "Traceback" not in p.stderr
        data = json.loads(p.stdout)
        assert data["ok"] is False and data["exit_code"] == 64


def test_watch_disconnect_preserves_secondary_devices_with_connected_false(tmp_path, monkeypatch):
    """Transient socket disconnect and broker refusal must preserve all devices in cloud-status.json
    with connected=False and updated 'at' instead of wiping the devices map."""
    status_path = tmp_path / "cloud-status.json"
    tok_path = tmp_path / "cloud-token.json"
    tok_path.write_text(json.dumps({
        "access_token": "tok_disc", "uid": "12345", "dev_id": "SER_PRIMARY_01", "expires_at": time.time() + 86400,
    }))
    monkeypatch.setenv("BAMBU_CLOUD_STATUS", str(status_path))
    monkeypatch.setenv("BAMBU_CLOUD_TOKEN", str(tok_path))

    # Seed an existing multi-device snapshot on disk
    old_ts = time.time() - 30.0
    bc.write_status({
        "connected": True,
        "device_id": "SER_PRIMARY_01",
        "at": old_ts,
        "print": {"dev_id": "SER_PRIMARY_01", "gcode_state": "IDLE", "nozzle_temper": 25},
        "devices": {
            "SER_PRIMARY_01": {
                "connected": True, "device_id": "SER_PRIMARY_01", "at": old_ts,
                "print": {"dev_id": "SER_PRIMARY_01", "gcode_state": "IDLE", "nozzle_temper": 25},
            },
            "SER_SECONDARY_02": {
                "connected": True, "device_id": "SER_SECONDARY_02", "at": old_ts,
                "print": {"dev_id": "SER_SECONDARY_02", "gcode_state": "RUNNING", "layer_num": 12},
            },
        },
    })

    # Simulate bound devices + transient socket connect failure inside watch()
    monkeypatch.setattr(
        bc, "_watch_bound_devices",
        lambda _t: ("SER_PRIMARY_01", ["SER_PRIMARY_01", "SER_SECONDARY_02"],
                    {"SER_PRIMARY_01": True, "SER_SECONDARY_02": True}, True),
    )

    def _boom_connect(*args, **kwargs):
        raise OSError("simulated transient disconnect")

    monkeypatch.setattr(bc.socket, "create_connection", _boom_connect)
    bc.watch(max_runtime_s=5.0)

    after = json.loads(status_path.read_text(encoding="utf-8"))
    assert after["connected"] is False
    assert "devices" in after
    assert set(after["devices"].keys()) == {"SER_PRIMARY_01", "SER_SECONDARY_02"}
    for sid in ("SER_PRIMARY_01", "SER_SECONDARY_02"):
        assert after["devices"][sid]["connected"] is False
        assert after["devices"][sid]["at"] == old_ts
        assert after["devices"][sid]["disconnected_at"] > old_ts
        assert status_store.is_device_explicitly_offline(
            sid, path=str(status_path), now=old_ts + status_store.DEFAULT_FRESH_S + 10.0,
        ) is False
    # Secondary device's prior print payload is preserved across transient disconnect
    assert after["devices"]["SER_SECONDARY_02"]["print"]["layer_num"] == 12


def test_camera_safe_id_collision_resistance():
    """Fix 18: Clean IDs stay verbatim while sanitized IDs append an 8-char sha256 digest."""
    assert camera._safe_id("lab") == "lab"
    assert camera._safe_id("p1s_01") == "p1s_01"
    s1 = camera._safe_id("lab-")
    s2 = camera._safe_id("lab")
    s3 = camera._safe_id("lab/")
    assert s1 != s2
    assert s1 != s3
    assert s1.startswith("lab_") and len(s1) == len("lab_") + 8


def test_camera_watch_device_id_isolates_per_printer_dir(tmp_path, monkeypatch):
    """cloud/camera.py watch(device_id=...) writes under CAMERA_DIR/<safe_id>/ without clobbering global printer.jpg."""
    cam_root = tmp_path / "camera_root"
    cam_root.mkdir()
    global_jpg = cam_root / "printer.jpg"
    global_jpg.write_bytes(b"GLOBAL_SENTINEL")
    monkeypatch.setattr(camera, "CAMERA_DIR", str(cam_root))

    dev_dir = cam_root / camera._safe_id("p3c/lab:01")
    dev_dir.mkdir(parents=True, exist_ok=True)
    # Trigger demand ONLY inside the per-printer dir
    (dev_dir / "want-direct").write_text("1")

    sample_jpg = b"\xff\xd8\xff\xe0TESTFRAME\xff\xd9"

    def fake_source(refresh_code=False):
        yield sample_jpg
        # Clear demand and stop loop cleanly via BaseException
        (dev_dir / "want-direct").unlink()
        raise KeyboardInterrupt()

    try:
        camera.watch(source=fake_source, device_id="p3c/lab:01")
    except KeyboardInterrupt:
        pass

    assert global_jpg.read_bytes() == b"GLOBAL_SENTINEL", "global CAMERA_DIR/printer.jpg must not be clobbered"
    assert (dev_dir / "printer.jpg").read_bytes() == sample_jpg
    st = json.loads((dev_dir / "printer-state.json").read_text(encoding="utf-8"))
    assert st["status"] == "streaming" and st["frames"] == 1
