"""End-to-end protocol & fault-injection tests for sim/virtual_printer.py and bin/sim-studio."""
import asyncio
import importlib.machinery
import importlib.util
import json
import pathlib
import ssl
import struct
import threading
import urllib.request

from sim import virtual_printer as vp


def _load_sim_studio():
    repo = pathlib.Path(__file__).resolve().parent.parent
    loader = importlib.machinery.SourceFileLoader("sim_studio", str(repo / "bin" / "sim-studio"))
    spec = importlib.util.spec_from_loader("sim_studio", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _encode_varint(n):
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        if n > 0:
            b |= 0x80
        out.append(b)
        if n == 0:
            break
    return bytes(out)


def _mqtt_connect_pkt(client_id, user, pwd):
    vh = b"\x00\x04MQTT\x04\xc2\x00\x3c"  # clean session + user + pass, keepalive 60
    pl = b""
    for s in (client_id, user, pwd):
        b = s.encode("utf-8")
        pl += struct.pack("!H", len(b)) + b
    body = vh + pl
    return bytes([0x10]) + _encode_varint(len(body)) + body


def _mqtt_subscribe_pkt(pid, topic):
    tb = topic.encode("utf-8")
    body = struct.pack("!H", pid) + struct.pack("!H", len(tb)) + tb + b"\x00"
    return bytes([0x82]) + _encode_varint(len(body)) + body


def _mqtt_publish_pkt(topic, obj):
    tb = topic.encode("utf-8")
    mb = json.dumps(obj).encode("utf-8")
    body = struct.pack("!H", len(tb)) + tb + mb
    return bytes([0x30]) + _encode_varint(len(body)) + body


async def _read_pkt(reader):
    b0 = (await asyncio.wait_for(reader.readexactly(1), timeout=5.0))[0]
    mult, length = 1, 0
    while True:
        byte = (await asyncio.wait_for(reader.readexactly(1), timeout=5.0))[0]
        length += (byte & 0x7F) * mult
        if not (byte & 0x80):
            break
        mult *= 128
    payload = await asyncio.wait_for(reader.readexactly(length), timeout=5.0) if length else b""
    return b0, payload


def _parse_publish_payload(payload):
    tlen = struct.unpack("!H", payload[:2])[0]
    topic = payload[2:2 + tlen].decode("utf-8")
    raw = payload[2 + tlen:].decode("utf-8")
    return topic, raw, json.loads(raw)


def test_virtual_printer_protocols_and_http_control(tmp_path):
    """Verify TLS MQTT, 4-space indented JSON, Bind 3000/3002, FTPS upload, and HTTP fault injection."""
    state = vp.VirtualPrinterState(model="H3C", ams_preset="ams_3h", access_code="87654321")
    ca_crt, pr_crt, pr_key = vp.ensure_sim_certs(tmp_path / "certs", state.serial)

    client_ssl = ssl.create_default_context(cafile=str(ca_crt))
    client_ssl.check_hostname = False  # connecting by IP 127.0.0.1 with CN=serial + SAN=IP:127.0.0.1

    async def _exercise():
        printer = vp.VirtualBambuPrinter(
            state, pr_crt, pr_key, bind_ip="127.0.0.1",
            mqtt_port=0, bind_plain_port=0, bind_tls_port=0, ftps_port=0,
            enable_ssdp=False, upload_dir=tmp_path / "uploads",
        )
        await printer.start()
        loop = asyncio.get_running_loop()
        ctl = vp.start_control_http(
            state, printer, loop, host="127.0.0.1", port=0,
            cloud_status_out=tmp_path / "cloud-status.json",
        )
        ctl_port = ctl.server_address[1]
        try:
            # 1. Bad access code is rejected with CONNACK rc=4
            r, w = await asyncio.open_connection("127.0.0.1", printer.actual_ports["mqtt"], ssl=client_ssl)
            w.write(_mqtt_connect_pkt("sim-bad", "bblp", "wrong"))
            await w.drain()
            b0, pl = await _read_pkt(r)
            assert (b0 >> 4) == 2 and pl == b"\x00\x04"
            w.close()

            # 2. Good access code connects, receives 4-space indented push_status for H3C 9-slot AMS 3H
            r, w = await asyncio.open_connection("127.0.0.1", printer.actual_ports["mqtt"], ssl=client_ssl)
            w.write(_mqtt_connect_pkt("sim-ok", "bblp", "87654321"))
            await w.drain()
            b0, pl = await _read_pkt(r)
            assert (b0 >> 4) == 2 and pl == b"\x00\x00"

            w.write(_mqtt_subscribe_pkt(1, f"device/{state.serial}/report"))
            await w.drain()
            b0, _ = await _read_pkt(r)
            assert (b0 >> 4) == 9  # SUBACK
            b0, pl = await _read_pkt(r)
            assert (b0 >> 4) == 3
            topic, raw_json, msg = _parse_publish_payload(pl)
            assert topic == f"device/{state.serial}/report"
            assert "\n    \"print\":" in raw_json, "push_status must use 4-space indent for Studio pre-flight"
            units = msg["print"]["ams"]["ams"]
            assert len(units) == 1 and units[0]["id"] == "32" and units[0]["info"] == "6"
            assert len(units[0]["tray"]) == 9

            # 3. get_version returns H3C product_name and serial
            w.write(_mqtt_publish_pkt(f"device/{state.serial}/request",
                                      {"info": {"command": "get_version", "sequence_id": "42"}}))
            await w.drain()
            _, pl = await _read_pkt(r)
            _, _, vmsg = _parse_publish_payload(pl)
            assert vmsg["info"]["command"] == "get_version"
            assert vmsg["info"]["module"][0]["product_name"] == "H3C"
            assert vmsg["info"]["module"][0]["sn"] == state.serial

            # 4. ledctrl + gcode_line + ams_filament_setting + project_file mutate simulated state
            w.write(_mqtt_publish_pkt(f"device/{state.serial}/request",
                                      {"system": {"command": "ledctrl", "led_node": "chamber_light", "led_mode": "on"}}))
            await w.drain()
            _, pl = await _read_pkt(r)
            _, _, lmsg = _parse_publish_payload(pl)
            assert lmsg["print"]["lights_report"][0]["mode"] == "on"

            w.write(_mqtt_publish_pkt(f"device/{state.serial}/request",
                                      {"print": {"command": "ams_filament_setting", "ams_id": 32,
                                                 "tray_id": 8, "tray_color": "ABCDEF11", "tray_type": "PETG"}}))
            await w.drain()
            _, pl = await _read_pkt(r)
            _, _, amsg = _parse_publish_payload(pl)
            assert amsg["print"]["ams"]["ams"][0]["tray"][8]["tray_color"] == "ABCDEF11"
            assert amsg["print"]["ams"]["ams"][0]["tray"][8]["tray_type"] == "PETG"

            w.write(_mqtt_publish_pkt(f"device/{state.serial}/request",
                                      {"print": {"command": "project_file", "sequence_id": "7",
                                                 "file": "benchy.gcode.3mf", "subtask_name": "benchy"}}))
            await w.drain()
            _, pl = await _read_pkt(r)
            _, _, pmsg = _parse_publish_payload(pl)
            assert pmsg["print"]["command"] == "project_file" and pmsg["print"]["result"] == "SUCCESS"
            w.close()

            # 5. BindServer plain (3000) and TLS (3002) detect handshake
            for port_key, use_ssl in (("bind_plain", False), ("bind_tls", True)):
                br, bw = await asyncio.open_connection(
                    "127.0.0.1", printer.actual_ports[port_key],
                    ssl=client_ssl if use_ssl else None,
                )
                req = json.dumps({"login": {"command": "detect", "sequence_id": "20001"}}).encode()
                bw.write(b"\xa5\xa5" + struct.pack("<H", 4 + len(req) + 2) + req + b"\xa7\xa7")
                await bw.drain()
                hdr = await asyncio.wait_for(br.readexactly(4), timeout=5.0)
                assert hdr[:2] == b"\xa5\xa5"
                tlen = struct.unpack("<H", hdr[2:4])[0]
                rest = await asyncio.wait_for(br.readexactly(tlen - 4), timeout=5.0)
                assert rest[-2:] == b"\xa7\xa7"
                rep = json.loads(rest[:-2].decode())
                assert rep["login"]["model"] == "N10" and rep["login"]["id"] == state.serial
                bw.close()

            # 6. Implicit FTPS upload of a .gcode.3mf file
            fr, fw = await asyncio.open_connection("127.0.0.1", printer.actual_ports["ftps"], ssl=client_ssl)
            assert (await fr.readline()).startswith(b"220")
            for cmd, expect in ((b"USER bblp\r\n", b"331"), (b"PASS 87654321\r\n", b"230"),
                                (b"PBSZ 0\r\n", b"200"), (b"PROT P\r\n", b"200"), (b"TYPE I\r\n", b"200")):
                fw.write(cmd)
                await fw.drain()
                assert (await fr.readline()).startswith(expect)
            fw.write(b"PASV\r\n")
            await fw.drain()
            pasv_line = (await fr.readline()).decode()
            assert pasv_line.startswith("227")
            nums = [int(x) for x in pasv_line.split("(")[1].split(")")[0].split(",")]
            dport = nums[4] * 256 + nums[5]
            dr, dw = await asyncio.open_connection("127.0.0.1", dport, ssl=client_ssl)
            fw.write(b"STOR plate_1.gcode.3mf\r\n")
            await fw.drain()
            assert (await fr.readline()).startswith(b"150")
            dw.write(b"PK\x03\x04SIMULATED-3MF-BYTES")
            await dw.drain()
            dw.close()
            assert (await fr.readline()).startswith(b"226")
            fw.write(b"QUIT\r\n")
            await fw.drain()
            fw.close()
            assert (tmp_path / "uploads" / "plate_1.gcode.3mf").read_bytes() == b"PK\x03\x04SIMULATED-3MF-BYTES"

            # 7. HTTP control API: hot-switch to P3C 7-slot AMS 3P + inject HMS fault
            def _http(method, path, body=None):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{ctl_port}{path}", method=method,
                    data=json.dumps(body).encode() if body is not None else None,
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read())

            sw = await asyncio.to_thread(_http, "POST", "/preset", {"model": "P3C", "ams_preset": "ams_3p"})
            assert sw["model"] == "P3C" and sw["model_id"] == "N11"
            assert len(sw["cloud_status"]["ams"][0]["tray"]) == 7

            fl = await asyncio.to_thread(_http, "POST", "/fault", {
                "print_error": 50348044,
                "hms": [{"attr": 117440512, "code": 65543}],
                "ams_dry_time": 45,
            })
            assert fl["print_error"] == 50348044 and len(fl["hms"]) == 1
            mirrored = json.loads((tmp_path / "cloud-status.json").read_text())
            assert mirrored["model"] == "P3C" and mirrored["print_error"] == 50348044
            assert mirrored["ams"][0]["dry_time"] == 45
        finally:
            ctl.shutdown()
            await printer.stop()

    asyncio.run(_exercise())


def test_sim_studio_cert_install_and_restore(tmp_path):
    """bin/sim-studio install_cert is idempotent, creates a stock backup, and restore_cert reverts cleanly."""
    sim_studio = _load_sim_studio()
    ca_crt, _, _ = vp.ensure_sim_certs(tmp_path / "ca", "33000S000000001")
    cer = tmp_path / "printer.cer"
    bak = tmp_path / "printer.cer.before-bam-sim"
    stock = "-----BEGIN CERTIFICATE-----\nSTOCK\n-----END CERTIFICATE-----\n"
    cer.write_text(stock, encoding="utf-8")

    r1 = sim_studio.install_cert(ca_crt, cer_path=cer, backup_path=bak)
    assert r1["changed"] is True and bak.read_text() == stock
    assert ca_crt.read_text().strip() in cer.read_text()

    r2 = sim_studio.install_cert(ca_crt, cer_path=cer, backup_path=bak)
    assert r2["changed"] is False

    r3 = sim_studio.restore_cert(cer_path=cer, backup_path=bak)
    assert r3["restored"] is True and cer.read_text() == stock


def test_ac7_sim_studio_cow_clone_zero_symlinks_user_access_code_and_lock(tmp_path):
    """AC-7: APFS CoW clone leaves stock app untouched, seeds user_access_code, zero symlinks, SSDP off, exclusive lock."""
    import hashlib
    import os
    import plistlib
    from pathlib import Path
    from tests import e2e_bsgui_real_studio as real_e2e

    sim_studio = _load_sim_studio()
    ca_crt, _, _ = vp.ensure_sim_certs(tmp_path / "ca", "33100S000000001")

    # Build fake stock BambuStudio.app bundle
    stock_app = tmp_path / "StockBambuStudio.app"
    (stock_app / "Contents" / "Resources" / "cert").mkdir(parents=True)
    stock_cer = stock_app / "Contents" / "Resources" / "cert" / "printer.cer"
    stock_cer.write_text("-----BEGIN CERTIFICATE-----\nSTOCK\n-----END CERTIFICATE-----\n", encoding="utf-8")
    with open(stock_app / "Contents" / "Info.plist", "wb") as fh:
        plistlib.dump({"CFBundleIdentifier": "com.bambulab.bambu-studio", "CFBundleShortVersionString": "02.09.02.65", "CFBundleVersion": "1"}, fh)
    stock_sha_before = hashlib.sha256(stock_cer.read_bytes()).hexdigest()

    clone_app = tmp_path / "sim-app" / "BambuStudioSim.app"
    meta_path = tmp_path / "sim-app" / "clone-meta.json"
    r1 = sim_studio.prepare_studio_clone(ca_crt, stock_app=stock_app, clone_app=clone_app, meta_path=meta_path, sign_clone=False)
    assert r1["changed"] is True
    assert hashlib.sha256(stock_cer.read_bytes()).hexdigest() == stock_sha_before, "Stock printer.cer must remain byte-identical"

    # Refuses to overwrite stock bundle itself (including case-variant path on case-insensitive APFS)
    for bad_clone in (stock_app, stock_app.parent / stock_app.name.lower()):
        if not bad_clone.exists():
            continue
        try:
            sim_studio.prepare_studio_clone(ca_crt, stock_app=stock_app, clone_app=bad_clone, meta_path=meta_path, sign_clone=False)
            raise AssertionError(f"Expected prepare_studio_clone to refuse cloning over {bad_clone}")
        except ValueError as e:
            assert "Refusing to clone over" in str(e)
    assert stock_cer.is_file(), "Stock printer.cer must survive refused self-clone attempt"
    assert ca_crt.read_text().strip() in (clone_app / "Contents" / "Resources" / "cert" / "printer.cer").read_text()
    with open(clone_app / "Contents" / "Info.plist", "rb") as fh:
        clone_pl = plistlib.load(fh)
    assert clone_pl["CFBundleIdentifier"] == sim_studio.CLONE_BUNDLE_ID

    # Idempotent refresh when stock version & CA unchanged
    r2 = sim_studio.prepare_studio_clone(ca_crt, stock_app=stock_app, clone_app=clone_app, meta_path=meta_path, sign_clone=False)
    assert r2["changed"] is False

    # Isolated farm datadir: CoW copies (ZERO symlinks into real profile), seeds user_access_code + access_code + ip_address
    fake_real_profile = tmp_path / "real_profile"
    for sub in ("plugins", "system", "printers", "hms"):
        (fake_real_profile / sub).mkdir(parents=True)
        (fake_real_profile / sub / "marker.txt").write_text("stock", encoding="utf-8")
    specs = sim_studio.build_farm_specs("P1S,P3C,H2D")
    datadir = tmp_path / "isolated_dd"
    sim_studio.prepare_isolated_farm_datadir(datadir, specs, real_profile=fake_real_profile, park_index=0)
    assert sim_studio.verify_no_profile_symlinks(datadir, real_profile=fake_real_profile) is True
    conf = json.loads((datadir / "BambuStudio.conf").read_text(encoding="utf-8"))
    assert conf["app"]["slicer_uuid"] == sim_studio.SIM_SLICER_UUID
    for s in specs:
        assert conf["ip_address"][s["serial"]] == s["ip"]
        assert conf["access_code"][s["serial"]] == s["access_code"]
        assert conf["user_access_code"][s["serial"]] == s["access_code"]
        enc_ip = conf["user_access_dev_ip"][s["serial"]]
        assert enc_ip == sim_studio.encode_studio_dev_ip(s["ip"], sim_studio.SIM_SLICER_UUID)
        assert enc_ip != s["ip"] and len(enc_ip) == len(s["ip"]) * 2
        assert sim_studio.decode_studio_dev_ip(enc_ip, sim_studio.SIM_SLICER_UUID) == s["ip"]

    # Deliberate symlink into real profile MUST fail closed (POSIX hosts)
    import sys as _sys
    if _sys.platform != "win32":
        (datadir / "bad_link").symlink_to(fake_real_profile / "system")
        try:
            sim_studio.verify_no_profile_symlinks(datadir, real_profile=fake_real_profile)
            raise AssertionError("Expected verify_no_profile_symlinks to fail on symlink into real profile")
        except RuntimeError as e:
            assert "Isolation violation" in str(e)

    # Farm starts with SSDP off and zero privileged ports (bind on 127.0.0.1 ephemeral ports for CI portability)
    ephem_specs = [dict(specs[0], ip="127.0.0.1", ctl_port=0)]

    async def _check_farm():
        _ca, insts = await sim_studio.start_virtual_studio_farm(
            ephem_specs, tmp_path / "fcerts", tmp_path / "fdd",
            real_profile=fake_real_profile, mqtt_port=0, bind_plain_port=0, bind_tls_port=0,
        )
        try:
            vp_obj = insts[0]["vp"]
            assert vp_obj.enable_ssdp is False
            assert vp_obj.ftps_port is None
            assert vp_obj.camera_rtsps_port is None
        finally:
            await sim_studio.stop_virtual_studio_farm(insts)

    asyncio.run(_check_farm())

    # Exclusive flock rejects concurrent clone launch (POSIX hosts); assert_isolated_telemetry_paths refuses live defaults
    if _sys.platform != "win32":
        lock_p = tmp_path / "clone.lock"
        with real_e2e.acquire_clone_lock(lock_p):
            try:
                with real_e2e.acquire_clone_lock(lock_p):
                    raise AssertionError("Expected concurrent clone lock acquisition to fail")
            except RuntimeError as e:
                assert "already holds" in str(e)

    try:
        real_e2e.assert_isolated_telemetry_paths(Path(os.path.expanduser("~/.bambuild")), tmp_path / "cs.json")
        raise AssertionError("Expected live BAMBUILD_HOME refusal")
    except RuntimeError as e:
        assert "live directory" in str(e)

    try:
        real_e2e.assert_isolated_telemetry_paths(Path(os.path.expanduser("~/.bambuild/sub/nested")), tmp_path / "cs.json")
        raise AssertionError("Expected nested live BAMBUILD_HOME refusal")
    except RuntimeError as e:
        assert "live directory" in str(e)


def test_sim_studio_single_printer_cli_partial_farm_cleanup_and_clean_conf(tmp_path, monkeypatch):
    """P0-2: single-printer mode forces --no-ssdp + unprivileged --ftps-port + clone_app; partial farm cleans up; clean conf."""
    import socket
    import subprocess
    from pathlib import Path

    sim_studio = _load_sim_studio()

    # 1. _default_studio_app() resolves lazily and refuses BSGUI_APP pointing to clone
    monkeypatch.setenv("BSGUI_APP", str(sim_studio.DEFAULT_CLONE_APP))
    assert sim_studio._default_studio_app() == sim_studio.STUDIO_APP
    custom_stock = tmp_path / "CustomStockBambuStudio.app"
    monkeypatch.setenv("BSGUI_APP", str(custom_stock))
    assert sim_studio._default_studio_app() == custom_stock
    monkeypatch.delenv("BSGUI_APP", raising=False)

    # 2. prepare_isolated_farm_datadir strips personal/account keys from real BambuStudio.conf
    fake_real_profile = tmp_path / "real_profile_personal"
    fake_real_profile.mkdir(parents=True)
    (fake_real_profile / "BambuStudio.conf").write_text(json.dumps({
        "app": {
            "preset_folder": "1234567890",
            "slicer_uuid": "secret-uuid-abc",
            "last_export_path": str(tmp_path / "private" / "models"),
            "sync_user_preset": True,
            "user_bed_type": "Cool Plate SuperTack",
            "privacy_version": "00.00.00.01",
            "version": "02.09.02.99",
        },
        "presets": {"machine": "My Personal Preset"},
        "header": "BambuStudio 02.09.02.99",
    }), encoding="utf-8")
    specs = sim_studio.build_farm_specs("P1S,H2D")
    clean_dd = tmp_path / "clean_dd"
    sim_studio.prepare_isolated_farm_datadir(clean_dd, specs, real_profile=fake_real_profile, park_index=0)
    clean_conf = json.loads((clean_dd / "BambuStudio.conf").read_text(encoding="utf-8"))
    for personal_key in ("preset_folder", "last_export_path", "sync_user_preset", "user_bed_type"):
        assert personal_key not in clean_conf["app"], f"Personal key {personal_key!r} leaked into isolated BambuStudio.conf"
    assert clean_conf["app"]["slicer_uuid"] == sim_studio.SIM_SLICER_UUID
    assert clean_conf["app"]["slicer_uuid"] != "secret-uuid-abc"
    assert "presets" not in clean_conf
    assert clean_conf["app"]["single_instance"] is False
    assert clean_conf["app"]["show_home_page"] is False
    assert clean_conf["app"]["version"] == "02.09.02.99"

    # 3. Single-printer CLI mode passes --no-ssdp, --ftps-port 10990 (default), and launches clone_app (not stock STUDIO_APP)
    spawned = []
    clone_prepared = []
    lock_events = []

    class _FakeProc:
        def __init__(self, argv):
            self.argv = list(argv)
            self._exited = False
            self.terminated = False
            self.killed = False

        def poll(self):
            return 0 if self._exited else None

        def wait(self, timeout=None):
            self._exited = True
            return 0

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True
            self._exited = True

    import contextlib as _cl

    @_cl.contextmanager
    def _fake_lock(lock_path=None):
        lock_events.append("enter")
        try:
            yield tmp_path / ".lock"
        finally:
            lock_events.append("exit")

    def _fake_popen(argv, *a, **kw):
        p = _FakeProc(argv)
        spawned.append(p)
        return p

    clone_app = tmp_path / "custom-clone" / "BambuStudioSim.app"
    fake_ca = tmp_path / "single-certs" / "ca.crt"
    fake_ca.parent.mkdir(parents=True, exist_ok=True)
    fake_ca.write_text("-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----\n", encoding="utf-8")
    monkeypatch.setattr(sim_studio, "ensure_sim_certs", lambda *a, **kw: (fake_ca, fake_ca, fake_ca))
    monkeypatch.setattr(sim_studio, "acquire_clone_lock", _fake_lock)
    monkeypatch.setattr(sim_studio, "prepare_studio_clone", lambda ca, clone_app=None, **kw: clone_prepared.append(Path(clone_app)) or {"clone_app": str(clone_app)})
    monkeypatch.setattr(sim_studio, "REAL_STUDIO_PROFILE", fake_real_profile)
    monkeypatch.setattr(subprocess, "Popen", _fake_popen)

    sim_studio.main([
        "--model", "P1S",
        "--cert-dir", str(tmp_path / "single-certs"),
        "--datadir", str(tmp_path / "single-dd"),
        "--clone-app", str(clone_app),
        "--launch-studio",
    ])
    assert lock_events == ["enter", "exit"]
    assert clone_prepared == [clone_app]
    assert len(spawned) == 2
    vp_argv = spawned[0].argv
    st_argv = spawned[1].argv
    assert "--no-ssdp" in vp_argv
    assert "--ftps-port" in vp_argv
    assert vp_argv[vp_argv.index("--ftps-port") + 1] == "10990"
    assert st_argv[0] == str(clone_app / "Contents" / "MacOS" / "BambuStudio")
    assert str(sim_studio.STUDIO_APP) not in st_argv[0]

    # 3b. R8-7: single-printer --launch-studio acquires acquire_clone_lock() BEFORE prepare_isolated_datadir()
    dd_locked = tmp_path / "locked-dd"
    dd_locked.mkdir(parents=True)
    sentinel_conf = dd_locked / "BambuStudio.conf"
    sentinel_conf.write_text('{"sentinel": true}\n', encoding="utf-8")
    prep_called = []

    @_cl.contextmanager
    def _failing_lock(lock_path=None):
        raise RuntimeError("lock busy")
        yield

    monkeypatch.setattr(sim_studio, "acquire_clone_lock", _failing_lock)
    monkeypatch.setattr(sim_studio, "prepare_isolated_datadir", lambda *a, **kw: prep_called.append(a))
    try:
        sim_studio.main([
            "--model", "P1S",
            "--cert-dir", str(tmp_path / "single-certs"),
            "--datadir", str(dd_locked),
            "--clone-app", str(clone_app),
            "--launch-studio",
        ])
        raise AssertionError("Expected RuntimeError when clone lock is held")
    except RuntimeError as exc:
        assert "lock busy" in str(exc)
    assert prep_called == [], "prepare_isolated_datadir must NOT run before acquire_clone_lock succeeds"
    assert json.loads(sentinel_conf.read_text(encoding="utf-8")) == {"sentinel": True}

    # 4. _terminate_process escalates terminate -> wait(timeout) -> kill + wait
    class _HungProc:
        def __init__(self):
            self.calls = []
            self._alive = True

        def poll(self):
            return None if self._alive else -9

        def terminate(self):
            self.calls.append("terminate")

        def wait(self, timeout=None):
            self.calls.append(("wait", timeout))
            if self._alive:
                raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)
            return -9

        def kill(self):
            self.calls.append("kill")
            self._alive = False

    hp = _HungProc()
    sim_studio._terminate_process(hp, timeout=8)
    assert hp.calls == ["terminate", ("wait", 8), "kill", ("wait", 5)]


def test_sim_studio_partial_farm_cleanup_on_bind_error(tmp_path, monkeypatch):
    """P0-2: partial farm startup failure stops already-started 0..k-1 printers/sockets before re-raising."""
    import socket

    sim_studio = _load_sim_studio()
    fake_real_profile = tmp_path / "real_profile"
    fake_real_profile.mkdir(parents=True)
    specs = sim_studio.build_farm_specs("P1S,H2D")

    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    taken_ctl_port = blocker.getsockname()[1]
    stopped_batches = []
    orig_stop = sim_studio.stop_virtual_studio_farm

    async def _spy_stop(insts):
        stopped_batches.append(list(insts))
        return await orig_stop(insts)

    monkeypatch.setattr(sim_studio, "stop_virtual_studio_farm", _spy_stop)
    bad_specs = [
        dict(specs[0], ip="127.0.0.1", ctl_port=0),
        dict(specs[1], ip="127.0.0.1", ctl_port=taken_ctl_port),
    ]

    async def _check_partial_cleanup():
        try:
            await sim_studio.start_virtual_studio_farm(
                bad_specs, tmp_path / "pfcerts", tmp_path / "pfdd",
                real_profile=fake_real_profile, mqtt_port=0, bind_plain_port=0, bind_tls_port=0,
            )
            raise AssertionError("Expected partial farm startup to fail on conflicting ctl_port")
        except OSError:
            pass

    try:
        asyncio.run(_check_partial_cleanup())
    finally:
        blocker.close()

    assert len(stopped_batches) == 1
    assert len(stopped_batches[0]) == 1
    assert stopped_batches[0][0]["serial"] == specs[0]["serial"]

    # R8-7: Failing mid-way inside vp.start() (e.g. mqtt_port=0 succeeds, bind_plain_port fails)
    # MUST still call vp.stop() on the failing printer so its partially opened MQTT listener is closed!
    blocker2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker2.bind(("127.0.0.1", 0))
    blocker2.listen(1)
    taken_bind_port = blocker2.getsockname()[1]
    vp_stops = []
    orig_vp_stop = sim_studio.VirtualBambuPrinter.stop

    async def _spy_vp_stop(self):
        vp_stops.append((self.state.serial, dict(self.actual_ports)))
        return await orig_vp_stop(self)

    monkeypatch.setattr(sim_studio.VirtualBambuPrinter, "stop", _spy_vp_stop)
    single_spec = [dict(specs[0], ip="127.0.0.1", ctl_port=0)]

    async def _check_partial_vp_start_cleanup():
        try:
            await sim_studio.start_virtual_studio_farm(
                single_spec, tmp_path / "pfcerts2", tmp_path / "pfdd2",
                real_profile=fake_real_profile, mqtt_port=0, bind_plain_port=taken_bind_port, bind_tls_port=0,
            )
            raise AssertionError("Expected vp.start() to fail on conflicting bind_plain_port")
        except OSError:
            pass

    try:
        asyncio.run(_check_partial_vp_start_cleanup())
    finally:
        blocker2.close()

    assert len(vp_stops) == 1
    assert vp_stops[0][0] == specs[0]["serial"]
    assert "mqtt" in vp_stops[0][1], f"Expected partially bound mqtt port to be cleaned up: {vp_stops!r}"


def test_virtual_printer_fake_gateway_multicam_and_print_sim(tmp_path):
    """Verify drop-in Fake Gateway API, multi-camera JPEG/MJPEG feeds, and accelerated telemetry print sim."""
    from workspace import printers, video_recorder

    state = vp.VirtualPrinterState(model="H2D", ams_preset="ams_2pro_ht", access_code="12345678")
    _, pr_crt, pr_key = vp.ensure_sim_certs(tmp_path / "certs", state.serial)

    async def _exercise():
        printer = vp.VirtualBambuPrinter(
            state, pr_crt, pr_key, bind_ip="127.0.0.1",
            mqtt_port=0, bind_plain_port=None, bind_tls_port=None, ftps_port=None,
            enable_ssdp=False,
        )
        await printer.start()
        ctl = vp.start_control_http(state, printer, asyncio.get_running_loop(), host="127.0.0.1", port=0)
        base = f"http://127.0.0.1:{ctl.server_address[1]}"
        try:
            def _post(path, body):
                req = urllib.request.Request(
                    base + path, method="POST",
                    data=json.dumps(body).encode(),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read())

            def _get_bytes(path):
                with urllib.request.urlopen(base + path, timeout=5) as resp:
                    return resp.status, resp.headers.get("Content-Type", ""), resp.read()

            # 1. Step through PREPARE -> RUNNING -> FAILED and feed into PrinterManager + VideoRecorder telemetry
            await asyncio.to_thread(_post, "/sim/step", {"step": 1, "total_steps": 12})
            await asyncio.to_thread(_post, "/sim/step", {"step": 5, "total_steps": 12})

            pr_cfg = {
                "id": "sim-h2d", "name": "Sim H2D", "model": "H2D",
                "printer_num": 1, "gateway_url": base, "bsgui_url": "", "smart_plug_id": 1,
            }
            pm = printers.PrinterManager(printers=[pr_cfg])
            st1 = await asyncio.to_thread(pm.get_status, pr_cfg, True)
            assert st1["connected"] is True and st1["state"] == "RUNNING"
            assert st1["temperatures"]["nozzle_right"] is not None
            assert st1["temperatures"]["chamber_target"] == 55.0
            assert st1["cameras"] == ["liveview", "nozzle", "birdseye"]
            assert len(st1["ams_units"]) == 3  # AMS 2 Pro + 2x AMS-HT

            s1 = video_recorder.VideoRecorderManager._sample_telemetry(st1, 1, 0.0)
            assert s1["n2"] is not None and s1["ct"] == 55.0
            assert isinstance(s1.get("ams"), list) and len(s1["ams"]) == 3

            # Advance to swap + failure and verify event markers
            await asyncio.to_thread(_post, "/sim/step", {"step": 9, "total_steps": 12, "fail_at": 9})
            st2 = await asyncio.to_thread(pm.get_status, pr_cfg, True)
            s2 = video_recorder.VideoRecorderManager._sample_telemetry(
                st2, 2, 0.0, prev_sample=dict(s1, _hms_n=0, _perr=0)
            )
            ev_kinds = {e["kind"] for e in (s2.get("ev") or [])}
            assert "hms" in ev_kinds and "error" in ev_kinds

            # 2. Multi-camera JPEG snapshots return distinct valid JPEGs for all 3 angles
            snaps = {}
            for cam in ("liveview", "nozzle", "birdseye"):
                jpg, stamp = await asyncio.to_thread(pm.fetch_camera_snapshot, pr_cfg, 5.0, cam)
                assert jpg and jpg.startswith(b"\xff\xd8") and jpg.endswith(b"\xff\xd9")
                assert stamp is not None
                snaps[cam] = jpg
            assert snaps["liveview"] != snaps["nozzle"] and snaps["nozzle"] != snaps["birdseye"]

            # 3. MJPEG stream serves multipart/x-mixed-replace frames
            code, ctype, raw = await asyncio.to_thread(
                _get_bytes, "/api/v1/printers/1/camera/stream?cam=birdseye&frames=2&fps=15"
            )
            assert code == 200 and "multipart/x-mixed-replace" in ctype
            assert raw.count(b"--frame\r\n") == 2 and raw.count(b"\xff\xd8") >= 2

            # 4. Full end-to-end PrinterManager controls + send_print + preheat hold + ams_set
            pr_full = dict(pr_cfg, bsgui_url=base)
            await asyncio.to_thread(pm.set_light, pr_full, False)
            assert (await asyncio.to_thread(pm.get_status, pr_full, True))["chamber_light"] is False
            await asyncio.to_thread(pm.set_bed_temp, pr_full, 65)
            await asyncio.to_thread(pm.set_nozzle_temp, pr_full, 220)
            await asyncio.to_thread(pm.set_speed, pr_full, 3)
            ams_r = await asyncio.to_thread(pm.ams_set_best_effort, pr_full, "HT1", "112233", "Bambu", "PETG")
            assert ams_r["ok"] is True
            hold_id = await asyncio.to_thread(pm.create_preheat_hold, pr_full, str(tmp_path / "p.gcode.3mf"), ["A1"])
            await asyncio.to_thread(pm.delete_preheat_hold, pr_full, hold_id)
            sent = await asyncio.to_thread(
                pm.send_print, pr_full, str(tmp_path / "test_plate.gcode.3mf"), 1, ["A1", "HT1"], True, False
            )
            assert sent["ok"] is True and sent["sent"] is True
            await asyncio.to_thread(pm.control_print, pr_full, "pause")
            assert (await asyncio.to_thread(pm.get_status, pr_full, True))["state"] == "PAUSE"
            await asyncio.to_thread(pm.control_print, pr_full, "resume")
            assert (await asyncio.to_thread(pm.get_status, pr_full, True))["state"] == "RUNNING"
            await asyncio.to_thread(pm.control_print, pr_full, "stop")
            assert (await asyncio.to_thread(pm.get_status, pr_full, True))["state"] == "IDLE"
        finally:
            state.stop_print_simulation()
            ctl.shutdown()
            await printer.stop()

    asyncio.run(_exercise())
