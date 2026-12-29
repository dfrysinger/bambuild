"""Direct Bambu Lab LAN protocol client (TLS MQTT :8883 + implicit FTPS :990).

Zero-dependency stdlib implementation speaking official Bambu Lab LAN-mode wire
protocols (OpenBambuAPI):
  - MQTT 3.1.1 over TLS (:8883) with `bblp` / `<access_code>` authentication,
    `device/<serial>/report` delta merging, and `device/<serial>/request` control.
  - Implicit FTPS (:990) with TLS session reuse on passive data connections for
    `.gcode.3mf` uploads before `project_file` print start.

Access codes are kept in memory only and redacted from all error messages.
"""
import copy
import ftplib
import json
import os
import re
import socket
import ssl
import threading
import time

from bambu_core import printer_specs
from cloud import bambu_cloud

DEFAULT_MQTT_PORT = 8883
DEFAULT_FTPS_PORT = 990
KEEPALIVE_S = 60
PING_EVERY_S = 25.0
PING_TIMEOUT_S = 15.0
PUSHALL_EVERY_S = 60.0
SEND_PRINT_ACK_TIMEOUT_S = 10.0


class LanPrinterError(RuntimeError):
    """Raised when a Bambu LAN MQTT or FTPS operation fails."""


class LanAuthError(LanPrinterError):
    """Raised when the printer rejects the LAN access code."""


def _redact(text, secret=None):
    s = str(text or "")
    if secret:
        raw = str(secret)
        if raw:
            s = s.replace(raw, "<REDACTED>")
    return s


def _make_lan_ssl_context():
    """TLS client context for Bambu LAN printers (printers use self-signed/Bambu CA certs on LAN IPs)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


class _ImplicitFTP_TLS(ftplib.FTP_TLS):
    """ftplib.FTP_TLS subclass supporting implicit TLS (:990) and TLS session reuse on data sockets."""

    def connect(self, host="", port=0, timeout=-999, source_address=None):
        if host != "":
            self.host = host
        if port > 0:
            self.port = port
        if timeout != -999:
            self.timeout = timeout
        if source_address is not None:
            self.source_address = source_address
        self.af = socket.AF_INET
        raw_sock = socket.create_connection((self.host, self.port), self.timeout, self.source_address)
        try:
            self.sock = self.context.wrap_socket(raw_sock, server_hostname=self.host)
            self.file = self.sock.makefile("r", encoding=self.encoding)
            self.welcome = self.getresp()
        except Exception:
            try:
                (self.sock or raw_sock).close()
            except OSError:
                pass
            self.sock = None
            raise
        return self.welcome

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            sess = getattr(self.sock, "session", None)
            try:
                conn = self.context.wrap_socket(conn, server_hostname=self.host, session=sess)
            except (ssl.SSLError, TypeError):
                try:
                    conn = self.context.wrap_socket(conn, server_hostname=self.host)
                except Exception:
                    try:
                        conn.close()
                    except OSError:
                        pass
                    raise
            except Exception:
                try:
                    conn.close()
                except OSError:
                    pass
                raise
        return conn, size


def upload_ftps(host, access_code, local_path, remote_name=None, port=DEFAULT_FTPS_PORT,
                user="bblp", timeout=30.0):
    """Upload a .gcode.3mf file to a Bambu LAN printer over implicit FTPS (:990)."""
    fpath = os.path.abspath(local_path)
    if not os.path.isfile(fpath):
        raise LanPrinterError("upload file not found: %s" % fpath)
    raw_rname = remote_name if remote_name is not None else os.path.basename(fpath)
    if not isinstance(raw_rname, str):
        raise ValueError("invalid FTPS remote_name")
    if any(ch in raw_rname for ch in ("\r", "\n", "\x00")):
        raise ValueError("invalid FTPS remote_name: control characters are not allowed")
    rname = os.path.basename(raw_rname)
    if not rname or any(ch in rname for ch in ("\r", "\n", "\x00")):
        raise ValueError("invalid FTPS remote_name")
    ctx = _make_lan_ssl_context()
    ftp = _ImplicitFTP_TLS(context=ctx)
    try:
        ftp.connect(str(host).strip(), int(port or DEFAULT_FTPS_PORT), timeout=timeout)
        try:
            ftp.login(user=str(user or "bblp"), passwd=str(access_code or ""))
        except ftplib.error_perm as e:
            raise LanAuthError("FTPS authentication failed: %s" % _redact(e, access_code))
        ftp.prot_p()
        ftp.set_pasv(True)
        with open(fpath, "rb") as fh:
            ftp.storbinary("STOR " + rname, fh, blocksize=65536)
        try:
            ftp.quit()
        except Exception:
            ftp.close()
        return {"ok": True, "remote_name": rname, "bytes": os.path.getsize(fpath)}
    except LanPrinterError:
        try:
            ftp.close()
        except Exception:
            pass
        raise
    except Exception as e:
        try:
            ftp.close()
        except Exception:
            pass
        raise LanPrinterError("FTPS upload failed: %s" % _redact(e, access_code))


def _opt_float(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _opt_int(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _fan_raw_to_pct(val):
    """Convert Bambu firmware fan speed ('0'..'15' or 0..100) to 0.0..100.0%."""
    f = _opt_float(val)
    if f is None:
        return None
    if f <= 15.0:
        return round(max(0.0, min(100.0, (f / 15.0) * 100.0)), 1)
    return round(max(0.0, min(100.0, f)), 1)


def normalize_push_status(raw_print, model="P1S", serial="", connected=False, updated_at=None, now=None):
    """Normalize raw Bambu MQTT `push_status["print"]` into BamBuild's canonical printer status schema."""
    p = raw_print if isinstance(raw_print, dict) else {}
    now_ts = time.time() if now is None else float(now)
    upd = float(updated_at) if updated_at is not None else now_ts
    age_s = max(0.0, round(now_ts - upd, 2))
    caps = printer_specs.printer_capabilities_for_model(model)
    nozzle_count = int(caps.get("nozzle_count") or 1)
    has_chamber_heater = bool(caps.get("chamber_heater"))

    # AMS units & trays
    ams_block = p.get("ams") if isinstance(p.get("ams"), dict) else {}
    raw_units = ams_block.get("ams") if isinstance(ams_block.get("ams"), list) else []
    ams_list = []
    for u in raw_units:
        if not isinstance(u, dict):
            continue
        uid = _opt_int(u.get("id"))
        if uid is None:
            continue
        trays = []
        for tr in u.get("tray") or []:
            if not isinstance(tr, dict):
                continue
            tid = _opt_int(tr.get("id"))
            if tid is None:
                continue
            has_spool = bool(tr.get("tray_type") or tr.get("tray_color"))
            trays.append({
                "id": tid,
                "exists": has_spool,
                "tray_type": str(tr.get("tray_type") or ""),
                "tray_sub_brands": str(tr.get("tray_sub_brands") or ""),
                "tray_color": str(tr.get("tray_color") or ""),
                "remain": tr.get("remain"),
                "tray_info_idx": str(tr.get("tray_info_idx") or ""),
                "tag_uid": str(tr.get("tag_uid") or ""),
                "state": tr.get("state"),
            })
        ams_list.append({
            "id": uid,
            "info": u.get("info", "1"),
            "humidity_level": _opt_int(u.get("humidity")) or 0,
            "humidity_pct": _opt_int(u.get("humidity_raw")) or 0,
            "temp": _opt_float(u.get("temp")) or 0.0,
            "dry_time": _opt_int(u.get("dry_time")) or 0,
            "tray": trays,
        })

    # Chamber light from lights_report
    chamber_light = False
    for lr in p.get("lights_report") or []:
        if isinstance(lr, dict) and str(lr.get("node") or "") == "chamber_light":
            chamber_light = str(lr.get("mode") or "").lower() == "on"
            break

    # Dual-nozzle & rack extruder telemetry from print.device.extruder
    nozzle_right = None
    nozzle_right_target = None
    nozzle_rack = []
    active_nozzle = None
    dev_ext = ((p.get("device") or {}).get("extruder") or {}) if isinstance(p.get("device"), dict) else {}
    if isinstance(dev_ext, dict):
        active_nozzle = _opt_int(dev_ext.get("state"))
        ext_info = dev_ext.get("info") if isinstance(dev_ext.get("info"), list) else []
        for entry in ext_info:
            if not isinstance(entry, dict):
                continue
            if "snow" in entry:
                nozzle_rack.append(copy.deepcopy(entry))
            if nozzle_count == 2 and _opt_int(entry.get("id")) == 1 and entry.get("temp") is not None:
                packed = _opt_int(entry.get("temp"))
                if packed is not None:
                    nozzle_right = float(packed & 0xFFFF)
                    nozzle_right_target = float((packed >> 16) & 0xFFFF)

    # Chamber heater target (H-series / X1E / X2D via ctc.info)
    chamber_temp = _opt_float(p.get("chamber_temper"))
    chamber_target = None
    ctc_info = ((p.get("ctc") or {}).get("info") or {}) if isinstance(p.get("ctc"), dict) else {}
    if isinstance(ctc_info, dict) and has_chamber_heater:
        if chamber_temp is None and ctc_info.get("temp") is not None:
            chamber_temp = _opt_float(ctc_info.get("temp"))
        if ctc_info.get("target") is not None:
            chamber_target = _opt_float(ctc_info.get("target"))

    ams_status_raw = _opt_int(p.get("ams_status"))
    ams_status_main = ((ams_status_raw >> 8) & 0xFF) if ams_status_raw is not None else 0
    gstate = str(p.get("gcode_state") or "IDLE").upper() if connected else "OFFLINE"

    return {
        "connected": bool(connected),
        "online": bool(connected),
        "updated_at": upd,
        "status_age_s": age_s,
        "model": printer_specs.normalize_printer_model(model) or str(model or "P1S"),
        "serial": str(serial or ""),
        "state": gstate,
        "subtask_name": str(p.get("subtask_name") or ""),
        "layer_num": _opt_int(p.get("layer_num")) or 0,
        "total_layers": _opt_int(p.get("total_layer_num")) or 0,
        "progress": _opt_int(p.get("mc_percent")) or 0,
        "remaining_time": _opt_int(p.get("mc_remaining_time")) or 0,
        "stg_cur": _opt_int(p.get("stg_cur")),
        "chamber_light": chamber_light,
        "speed_level": _opt_int(p.get("spd_lvl")),
        "speed_pct": _opt_int(p.get("spd_mag")),
        "tray_now": ams_block.get("tray_now"),
        "ams_status_main": ams_status_main,
        "active_nozzle": active_nozzle,
        "wifi_signal": p.get("wifi_signal"),
        "bed_mm": list(caps.get("bed_mm") or [256.0, 256.0]),
        "cameras": list(caps.get("cameras") or ["liveview"]),
        "temperatures": {
            "bed": _opt_float(p.get("bed_temper")),
            "bed_target": _opt_float(p.get("bed_target_temper")),
            "nozzle": _opt_float(p.get("nozzle_temper")),
            "nozzle_target": _opt_float(p.get("nozzle_target_temper")),
            "nozzle_right": nozzle_right,
            "nozzle_right_target": nozzle_right_target,
            "chamber": chamber_temp,
            "chamber_target": chamber_target,
        },
        "fans": {
            "part": _fan_raw_to_pct(p.get("cooling_fan_speed")),
            "aux": _fan_raw_to_pct(p.get("big_fan1_speed")),
            "chamber": _fan_raw_to_pct(p.get("big_fan2_speed")),
        },
        "ams": ams_list,
        "nozzle_rack": nozzle_rack,
        "vt_tray": copy.deepcopy(p.get("vt_tray")) if isinstance(p.get("vt_tray"), dict) else None,
        "hms_errors": copy.deepcopy(p.get("hms")) if isinstance(p.get("hms"), list) else [],
        "print_error": _opt_int(p.get("print_error")) or 0,
    }


class BambuLanClient:
    """Persistent TLS MQTT + implicit FTPS client for a single Bambu Lab LAN printer."""

    def __init__(self, host, serial, access_code, model="P1S",
                 mqtt_port=DEFAULT_MQTT_PORT, ftps_port=DEFAULT_FTPS_PORT):
        self.host = str(host or "").strip()
        self.serial = str(serial or "").strip()
        self.access_code = str(access_code or "").strip()
        self.model = str(model or "P1S").strip()
        self.mqtt_port = int(mqtt_port or DEFAULT_MQTT_PORT)
        self.ftps_port = int(ftps_port or DEFAULT_FTPS_PORT)

        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._status_cv = threading.Condition(self._lock)
        self._sock = None
        self._connected = False
        self._last_error = None
        self._updated_at = 0.0
        self._status_seq = 0
        self._raw_print = {}
        self._seq = 1
        self._waiters = {}  # (command, sequence_id) -> [Event, result_dict_or_None]
        self._thread = None

    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run_loop, name=f"bambu-lan-{self.serial[:8]}", daemon=True,
            )
            self._thread.start()

    def close(self):
        self._stop.set()
        with self._lock:
            sock = self._sock
            self._sock = None
            self._connected = False
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)

    def _next_seq(self):
        with self._lock:
            self._seq += 1
            return str(self._seq)

    def _run_loop(self):
        backoff = 0.5
        report_topic = "device/%s/report" % self.serial
        request_topic = "device/%s/request" % self.serial
        pushall_bytes = json.dumps(
            {"pushing": {"sequence_id": "0", "command": "pushall", "version": 1, "push_target": 1}}
        ).encode("utf-8")

        while not self._stop.is_set():
            sock = None
            try:
                raw = socket.create_connection((self.host, self.mqtt_port), timeout=5.0)
                try:
                    ctx = _make_lan_ssl_context()
                    sock = ctx.wrap_socket(raw, server_hostname=self.host)
                except Exception:
                    try:
                        raw.close()
                    except OSError:
                        pass
                    raise
                sock.settimeout(5.0)
                reader = bambu_cloud.MqttPacketReader()
                cid = "bambuild-%d-%d" % (os.getpid(), id(self) % 100000)
                sock.sendall(bambu_cloud.pkt_connect(cid, "bblp", self.access_code, keepalive=KEEPALIVE_S))
                typ, _, body = reader.read_packet(sock)
                if typ != 2 or len(body) < 2 or body[1] != 0:
                    rc = body[1] if typ == 2 and len(body) > 1 else None
                    err = LanAuthError("LAN MQTT auth rejected (rc=%s)" % rc) if rc in (4, 5) else LanPrinterError(
                        "LAN MQTT CONNACK error (rc=%s)" % rc
                    )
                    with self._lock:
                        self._connected = False
                        self._last_error = str(err)
                    self._ready.set()
                    try:
                        sock.close()
                    except OSError:
                        pass
                    self._stop.wait(min(10.0, backoff * 4.0) if rc in (4, 5) else backoff)
                    backoff = min(backoff * 2.0, 10.0)
                    continue

                with self._lock:
                    self._sock = sock
                    self._connected = True
                    self._last_error = None
                    self._raw_print = {}

                with self._send_lock:
                    sock.sendall(bambu_cloud.pkt_subscribe(1, report_topic))
                    sock.sendall(bambu_cloud.pkt_publish(request_topic, pushall_bytes))

                backoff = 0.5
                now_init = time.monotonic()
                last_ping = last_push = last_rx_at = now_init
                ping_sent_at = None
                sock.settimeout(0.5)

                while not self._stop.is_set():
                    now_m = time.monotonic()
                    if ping_sent_at is not None and (now_m - ping_sent_at) >= PING_TIMEOUT_S:
                        raise ConnectionError("LAN MQTT PINGRESP timeout (%.1fs)" % (now_m - ping_sent_at))
                    if (now_m - last_rx_at) >= (KEEPALIVE_S + PING_TIMEOUT_S):
                        raise ConnectionError("LAN MQTT keepalive silence timeout (%.1fs)" % (now_m - last_rx_at))
                    if ping_sent_at is None and (now_m - last_ping) >= PING_EVERY_S:
                        with self._send_lock:
                            sock.sendall(bambu_cloud.PINGREQ)
                        last_ping = now_m
                        ping_sent_at = now_m
                    if now_m - last_push >= PUSHALL_EVERY_S:
                        with self._send_lock:
                            sock.sendall(bambu_cloud.pkt_publish(request_topic, pushall_bytes))
                        last_push = now_m
                    try:
                        typ, flags, body = reader.read_packet(sock)
                    except socket.timeout:
                        continue
                    last_rx_at = time.monotonic()
                    if typ == 13:  # PINGRESP
                        ping_sent_at = None
                        continue
                    if typ != 3:
                        continue
                    _, payload = bambu_cloud.parse_publish(flags, body)
                    try:
                        msg = json.loads(payload.decode("utf-8", errors="replace"))
                    except ValueError:
                        continue
                    self._handle_incoming(msg)
            except Exception as e:
                with self._lock:
                    self._connected = False
                    self._sock = None
                    self._last_error = _redact(e, self.access_code)
                    for waiter in list(self._waiters.values()):
                        waiter[0].set()
                    self._status_cv.notify_all()
                self._ready.set()
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                if not self._stop.is_set():
                    self._stop.wait(backoff)
                    backoff = min(backoff * 2.0, 10.0)

    def _handle_incoming(self, msg):
        if not isinstance(msg, dict):
            return
        with self._lock:
            p = msg.get("print")
            if isinstance(p, dict):
                cmd = str(p.get("command") or "")
                seq = str(p.get("sequence_id") or "")
                # Command acknowledgment packets (e.g. project_file SUCCESS/FAILED)
                if cmd and cmd != "push_status":
                    key = (cmd, seq)
                    if key in self._waiters:
                        self._waiters[key][1] = copy.deepcopy(p)
                        self._waiters[key][0].set()
                    # Also wake any wildcard sequence waiter for this command
                    if (cmd, "*") in self._waiters:
                        self._waiters[(cmd, "*")][1] = copy.deepcopy(p)
                        self._waiters[(cmd, "*")][0].set()
                if cmd in ("push_status", "") or "gcode_state" in p or "ams" in p or "bed_temper" in p:
                    # Only merge telemetry fields (never let a failed command ack clobber gcode_state)
                    if cmd == "push_status" or p.get("result") != "FAILED":
                        bambu_cloud.merge(self._raw_print, p)
                        self._updated_at = time.time()
                        self._status_seq += 1
                        self._ready.set()
                        self._status_cv.notify_all()
            info = msg.get("info")
            if isinstance(info, dict):
                cmd = str(info.get("command") or "")
                seq = str(info.get("sequence_id") or "")
                if (cmd, seq) in self._waiters:
                    self._waiters[(cmd, seq)][1] = copy.deepcopy(info)
                    self._waiters[(cmd, seq)][0].set()

    def get_status(self, wait_initial_s=2.5):
        """Return normalized status dict (waits briefly on first call for initial push_status)."""
        self.start()
        if not self._ready.is_set() and wait_initial_s > 0:
            self._ready.wait(timeout=wait_initial_s)
        with self._lock:
            connected = bool(self._connected and self._updated_at > 0)
            st = normalize_push_status(
                self._raw_print,
                model=self.model,
                serial=self.serial,
                connected=connected,
                updated_at=self._updated_at if self._updated_at > 0 else time.time(),
            )
            if not connected and self._last_error:
                st["lan_error"] = self._last_error
            return st

    def _publish(self, payload, wait_status_s=1.5, expect_cmd=None, expect_seq=None, wait_cmd_s=10.0):
        self.start()
        if not self._ready.is_set():
            self._ready.wait(timeout=3.0)
        waiter_key = None
        waiter = None
        with self._lock:
            sock = self._sock
            if not self._connected or sock is None:
                raise LanPrinterError(
                    "LAN printer %s is not connected (%s)" % (self.serial, self._last_error or "offline")
                )
            prev_status_seq = self._status_seq
            if expect_cmd:
                waiter_key = (str(expect_cmd), str(expect_seq or "*"))
                waiter = [threading.Event(), None]
                self._waiters[waiter_key] = waiter

        topic = "device/%s/request" % self.serial
        raw = json.dumps(payload).encode("utf-8")
        try:
            with self._send_lock:
                sock.sendall(bambu_cloud.pkt_publish(topic, raw))
        except OSError as e:
            if waiter_key is not None:
                with self._lock:
                    self._waiters.pop(waiter_key, None)
            raise LanPrinterError("LAN MQTT publish failed: %s" % _redact(e, self.access_code))

        if waiter is not None:
            waiter[0].wait(timeout=wait_cmd_s)
            with self._lock:
                self._waiters.pop(waiter_key, None)
            return waiter[1]

        if wait_status_s > 0:
            deadline = time.monotonic() + wait_status_s
            with self._status_cv:
                while self._status_seq == prev_status_seq and self._connected:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    self._status_cv.wait(timeout=rem)
        return None

    def control_print(self, action):
        act = str(action or "").strip().lower()
        if act not in ("pause", "resume", "stop"):
            raise ValueError("invalid print action: %r" % action)
        seq = self._next_seq()
        self._publish({"print": {"sequence_id": seq, "command": act, "param": ""}})
        return {"ok": True, "action": act}

    def set_light(self, on):
        seq = self._next_seq()
        self._publish({
            "system": {
                "sequence_id": seq,
                "command": "ledctrl",
                "led_node": "chamber_light",
                "led_mode": "on" if on else "off",
                "led_on_time": 500,
                "led_off_time": 500,
                "loop_times": 0,
                "interval_time": 0,
            }
        })
        return {"ok": True, "on": bool(on)}

    def set_nozzle_temp(self, target_c, nozzle=None):
        t = int(target_c)
        if nozzle == "right":
            prefix = "M104 T1 S%d\n" % t
        elif nozzle == "left":
            prefix = "M104 T0 S%d\n" % t
        else:
            prefix = "M104 S%d\n" % t
        seq = self._next_seq()
        self._publish({"print": {"sequence_id": seq, "command": "gcode_line", "param": prefix}})
        return {"ok": True, "target": t}

    def set_bed_temp(self, target_c):
        t = int(target_c)
        seq = self._next_seq()
        self._publish({"print": {"sequence_id": seq, "command": "gcode_line", "param": "M140 S%d\n" % t}})
        return {"ok": True, "target": t}

    def set_chamber_temp(self, target_c):
        t = int(target_c)
        seq = self._next_seq()
        self._publish({"print": {"sequence_id": seq, "command": "gcode_line", "param": "M141 S%d\n" % t}})
        return {"ok": True, "target": t}

    def send_gcode(self, gcode_str):
        lines = str(gcode_str or "").strip()
        if not lines:
            raise ValueError("gcode_str is empty")
        if not lines.endswith("\n"):
            lines += "\n"
        seq = self._next_seq()
        self._publish({"print": {"sequence_id": seq, "command": "gcode_line", "param": lines}})
        return {"ok": True, "gcode": lines.strip()}

    def set_fan(self, which, pct):
        fan_map = {"part": 1, "aux": 2, "chamber": 3}
        key = str(which or "").strip().lower()
        if key not in fan_map:
            raise ValueError("invalid fan channel: %r" % which)
        val = max(0.0, min(100.0, float(pct)))
        pwm = max(0, min(255, int(round(val / 100.0 * 255.0))))
        self.send_gcode("M106 P%d S%d\n" % (fan_map[key], pwm))
        return {"ok": True, "fan": key, "pct": round(val, 1), "pwm": pwm}

    def home(self, axes="XYZ"):
        raw = str(axes or "XYZ").strip().upper()
        if raw in ("ALL", "XYZ", ""):
            cmd = "G28\n"
            norm = "XYZ"
        elif raw == "XY":
            cmd = "G28 X Y\n"
            norm = "XY"
        elif raw == "Z":
            cmd = "G28 Z\n"
            norm = "Z"
        else:
            raise ValueError("invalid home axes: %r" % axes)
        self.send_gcode(cmd)
        return {"ok": True, "axes": norm}

    def jog(self, axis, delta_mm, feed=None):
        ax = str(axis or "").strip().upper()
        if ax not in ("X", "Y", "Z"):
            raise ValueError("invalid jog axis: %r" % axis)
        d = max(-50.0, min(50.0, float(delta_mm)))
        if abs(d) < 1e-4:
            raise ValueError("jog delta must be non-zero")
        f = int(feed or (900 if ax == "Z" else 3000))
        self.send_gcode("G91\nG0 %s%.3f F%d\nG90\n" % (ax, d, f))
        return {"ok": True, "axis": ax, "delta_mm": round(d, 3)}

    def extrude(self, delta_mm, feed=300):
        d = max(-50.0, min(50.0, float(delta_mm)))
        if abs(d) < 1e-4:
            raise ValueError("extrude delta must be non-zero")
        f = max(60, min(1200, int(feed or 300)))
        self.send_gcode("G91\nM83\nG1 E%.3f F%d\nG90\n" % (d, f))
        return {"ok": True, "delta_mm": round(d, 3)}

    def ams_load(self, ams_id, tray_id, target_temp=220, curr_temp=200, is_rack=False):
        uid = int(ams_id)
        tid = int(tray_id)
        if is_rack or uid in (printer_specs.AMS3H_UNIT_ID, printer_specs.AMS3P_UNIT_ID):
            return self.ams_batch_change([(uid, tid)], is_load=True)
        if uid == 254:
            target = 254
        elif uid in printer_specs.AMS_HT_UNIT_IDS:
            target = uid
        else:
            target = uid * 4 + tid
        seq = self._next_seq()
        self._publish({
            "print": {
                "sequence_id": seq,
                "command": "ams_change_filament",
                "target": int(target),
                "curr_temp": int(curr_temp),
                "tar_temp": int(target_temp),
            }
        })
        return {"ok": True, "ams_id": uid, "tray_id": tid, "target": target}

    def ams_unload(self, ams_id=None, tray_id=None, is_rack=False):
        if is_rack or (ams_id is not None and int(ams_id) in (printer_specs.AMS3H_UNIT_ID, printer_specs.AMS3P_UNIT_ID)):
            if ams_id is None or tray_id is None:
                raise ValueError("rack unload requires ams_id and tray_id")
            return self.ams_batch_change([(int(ams_id), int(tray_id))], is_load=False)
        seq = self._next_seq()
        self._publish({"print": {"sequence_id": seq, "command": "unload_filament", "param": ""}})
        return {"ok": True}

    def ams_batch_change(self, slots, is_load=True):
        req_arr = []
        for pair in (slots or ()):
            if isinstance(pair, dict):
                uid = int(pair["ams_id"])
                tid = int(pair.get("slot_id", pair.get("tray_id", 0)))
            else:
                uid, tid = int(pair[0]), int(pair[1])
            req_arr.append({"ams_id": uid, "slot_id": tid})
        if not req_arr:
            raise ValueError("at least one slot is required for batch load/unload")
        seq = self._next_seq()
        self._publish({
            "print": {
                "sequence_id": seq,
                "command": "multi_slot_ams_change_filament",
                "is_load": bool(is_load),
                "request_array": req_arr,
            }
        })
        return {"ok": True, "is_load": bool(is_load), "slots": req_arr}

    def ams_control(self, param):
        p = str(param or "").strip().lower()
        if p not in ("resume", "pause", "reset", "done"):
            raise ValueError("invalid ams_control param: %r" % param)
        seq = self._next_seq()
        self._publish({"print": {"sequence_id": seq, "command": "ams_control", "param": p}})
        return {"ok": True, "param": p}

    def ams_drying(self, ams_id, start=True, temp_c=55, duration_h=8, rotate_tray=False, cooling_temp_c=45):
        from bambu_core import drying_gcode
        uid = drying_gcode.validate_int_range(ams_id, "ams_id", min_val=0, max_val=255)
        mode = 1 if start else 0
        if start:
            t = drying_gcode.validate_int_range(temp_c, "temp_c", min_val=40, max_val=85, default=55)
            dur = drying_gcode.validate_int_range(duration_h, "duration_h", min_val=1, max_val=48, default=8)
            cool = drying_gcode.validate_int_range(cooling_temp_c, "cooling_temp_c", min_val=35, max_val=55, default=45)
        else:
            t = 0
            dur = 0
            cool = 0
        seq = self._next_seq()
        self._publish({
            "print": {
                "sequence_id": seq,
                "command": "ams_filament_drying",
                "ams_id": uid,
                "mode": mode,
                "temp": t,
                "cooling_temp": cool,
                "duration": dur,
                "humidity": 0,
                "rotate_tray": bool(rotate_tray) if start else False,
            }
        })
        return {"ok": True, "ams_id": uid, "drying": bool(start), "temp_c": t, "duration_h": dur}

    def set_speed(self, level):
        lvl = int(level)
        seq = self._next_seq()
        self._publish({"print": {"sequence_id": seq, "command": "print_speed", "param": str(lvl)}})
        return {"ok": True, "level": lvl}

    def set_ams_filament(self, ams_id, tray_id, color_hex=None, tray_type=None,
                         tray_info_idx=None, tray_sub_brands=None):
        seq = self._next_seq()
        body = {
            "sequence_id": seq,
            "command": "ams_filament_setting",
            "ams_id": int(ams_id),
            "tray_id": int(tray_id),
        }
        if color_hex:
            hx = str(color_hex).strip().lstrip("#").upper()
            if len(hx) == 6:
                hx += "FF"
            body["tray_color"] = hx
        if tray_type:
            body["tray_type"] = str(tray_type)
        if tray_info_idx:
            body["tray_info_idx"] = str(tray_info_idx)
        if tray_sub_brands:
            body["tray_sub_brands"] = str(tray_sub_brands)
        self._publish({"print": body})
        return {"ok": True, "ams_id": int(ams_id), "tray_id": int(tray_id)}

    def send_print(self, file_path, plate_num=1, ams_mapping=None, bed_leveling=True,
                   timelapse=False, use_ams=True, dry_run=False):
        fpath = os.path.abspath(file_path)
        if not os.path.isfile(fpath):
            raise LanPrinterError("sliced file not found: %s" % fpath)
        remote_name = os.path.basename(fpath)
        subtask = re.sub(r"(\.gcode)?\.3mf$", "", remote_name, flags=re.I) or remote_name
        pnum = int(plate_num or 1)
        mapping = list(ams_mapping) if ams_mapping is not None else [0]

        if dry_run:
            st = self.get_status()
            return {
                "ok": True,
                "sent": False,
                "dry_run": True,
                "state": st.get("state") or "IDLE",
                "job": subtask,
                "remote_name": remote_name,
                "ams_mapping": mapping,
            }

        # 1. Upload .gcode.3mf via implicit FTPS (:990)
        up = upload_ftps(
            self.host,
            self.access_code,
            fpath,
            remote_name=remote_name,
            port=self.ftps_port,
        )

        # 2. Dispatch Bambu LAN project_file MQTT command and await firmware acknowledgment
        seq = self._next_seq()
        cmd_payload = {
            "print": {
                "sequence_id": seq,
                "command": "project_file",
                "param": "Metadata/plate_%d.gcode" % pnum,
                "project_id": "0",
                "profile_id": "0",
                "task_id": "0",
                "subtask_id": "0",
                "subtask_name": subtask,
                "file": remote_name,
                "url": "ftp:///%s" % remote_name,
                "timelapse": bool(timelapse),
                "bed_type": "auto",
                "bed_leveling": bool(bed_leveling),
                "flow_cali": False,
                "vibration_cali": False,
                "layer_inspect": False,
                "use_ams": bool(use_ams),
                "ams_mapping": mapping,
            }
        }
        with self._lock:
            pre_status_seq = self._status_seq
            pre_raw = self._raw_print or {}
            pre_state = str(pre_raw.get("gcode_state") or "").upper()
            pre_subtask = str(pre_raw.get("subtask_name") or "").strip()
            pre_file = os.path.basename(str(pre_raw.get("gcode_file") or pre_raw.get("file") or "").strip())
            pre_mc_pct = pre_raw.get("mc_percent")
        ack = self._publish(
            cmd_payload,
            expect_cmd="project_file",
            expect_seq=seq,
            wait_cmd_s=SEND_PRINT_ACK_TIMEOUT_S,
        )
        if isinstance(ack, dict) and str(ack.get("result") or "").upper() == "FAILED":
            reason = ack.get("reason") or ("err_code=%s" % ack.get("err_code"))
            raise LanPrinterError("Printer rejected print job: %s" % reason)

        if ack is None:
            confirmed_state = None
            confirmed_layers = None
            with self._lock:
                if self._connected and self._status_seq > pre_status_seq:
                    raw_p = self._raw_print
                    gstate = str(raw_p.get("gcode_state") or "").upper()
                    cur_sub = str(raw_p.get("subtask_name") or "").strip()
                    cur_file = os.path.basename(str(raw_p.get("gcode_file") or raw_p.get("file") or "").strip())
                    fresh_transition = (
                        pre_state not in ("PREPARE", "RUNNING")
                        or (bool(pre_subtask) and bool(cur_sub) and cur_sub != pre_subtask)
                        or (bool(pre_file) and bool(cur_file) and cur_file != pre_file)
                        or (gstate == "PREPARE" and pre_state == "RUNNING")
                    )
                    if (
                        gstate in ("PREPARE", "RUNNING")
                        and (cur_sub == subtask or cur_file == remote_name)
                        and fresh_transition
                    ):
                        confirmed_state = gstate
                        confirmed_layers = _opt_int(raw_p.get("total_layer_num"))
                        _ = pre_mc_pct
            if confirmed_state is None:
                raise LanPrinterError("No print acknowledgement from printer")
            return {
                "ok": True,
                "sent": True,
                "dry_run": False,
                "job": subtask,
                "remote_name": up["remote_name"],
                "bytes": up["bytes"],
                "state": confirmed_state,
                "layers": confirmed_layers,
                "ack": None,
            }

        return {
            "ok": True,
            "sent": True,
            "dry_run": False,
            "job": subtask,
            "remote_name": up["remote_name"],
            "bytes": up["bytes"],
            "state": ack.get("gcode_state") or "PREPARE",
            "layers": ack.get("total_layer_num"),
            "ack": ack,
        }
