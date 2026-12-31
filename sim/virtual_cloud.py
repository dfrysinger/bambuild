#!/usr/bin/env python3
"""Local Virtual Bambu Cloud server for offline multi-model E2E qualification.

Provides authentic wire-level emulation of Bambu Lab's cloud stack strictly on
loopback (`127.0.0.1:<ephemeral>`):
  - HTTP `/v1/iot-service/api/user/bind` enforcing `Authorization: Bearer <token>`
    and returning authentic BBL.json `dev_model_name` / `dev_product_name` payloads.
  - Multi-device TLS Cloud MQTT 3.1.1 broker backed by `sim.virtual_printer.VirtualPrinterState`,
    authenticating `u_<uid>` + `<token>` with a disposable local CA + leaf cert so
    `ssl.create_default_context()` verifies TLS natively via `SSL_CERT_FILE` (zero weakening).
  - Dynamic runtime fleet mutations (`add_printer`, `remove_printer`, `set_online`,
    `rotate_access_code`) and optional loopback camera binding (`tls_jpeg` / `rtsps`).
"""
import asyncio
import copy
import json
import os
import shutil
import socket
import ssl
import struct
import tempfile
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from bambu_core import printer_specs
from sim import virtual_printer as vp

# Authentic BambuStudio BBL.json `(dev_product_name, dev_model_name)` mapping for all 16 models.
CLOUD_MODEL_METADATA = {
    "A1_MINI": ("A1 mini", "N1"),
    "A1": ("A1", "N2S"),
    "P1P": ("P1P", "C11"),
    "P1S": ("P1S", "C12"),
    "P2S": ("P2S", "N7"),
    "P3C": ("P3C", "N11"),
    "X1C": ("X1 Carbon", "BL-P001"),
    "X1": ("X1", "BL-P002"),
    "X1E": ("X1E", "C13"),
    "X2D": ("X2D", "N6"),
    "A2L": ("A2L", "N9"),
    "H2S": ("H2S", "O1S"),
    "H2D": ("H2D", "O1D"),
    "H2D_PRO": ("H2D Pro", "O1E"),
    "H2C": ("H2C", "O1C2"),
    "H3C": ("H3C", "N10"),
}


def _le_ipv4_int(ip_str):
    return struct.unpack("<I", socket.inet_aton(ip_str))[0]


def _parse_topic_list(payload, has_qos=True):
    """Parse MQTT SUBSCRIBE / UNSUBSCRIBE packet -> (pid_bytes, [topic, ...])."""
    if len(payload) < 2:
        return b"\x00\x00", []
    pid = payload[:2]
    idx = 2
    topics = []
    while idx + 2 <= len(payload):
        tlen = struct.unpack("!H", payload[idx:idx + 2])[0]
        idx += 2
        if idx + tlen > len(payload):
            break
        topics.append(payload[idx:idx + tlen].decode("utf-8", "replace"))
        idx += tlen
        if has_qos:
            idx += 1  # QoS byte
    return pid, topics


@dataclass
class VirtualCloudDevice:
    """Single cloud-bound printer backed by `VirtualPrinterState`."""

    serial: str
    model: str
    dev_product_name: str
    dev_model_name: str
    state: vp.VirtualPrinterState
    lan_ip: str = "10.99.0.10"
    online: bool = True
    nozzle_diameter: float = 0.4
    camera_mode: str = None
    camera_port: int = None
    _camera_printer: object = field(default=None, repr=False)

    def bind_record(self):
        return {
            "dev_id": self.serial,
            "name": self.state.name,
            "dev_product_name": self.dev_product_name,
            "dev_model_name": self.dev_model_name,
            "dev_access_code": self.state.access_code,
            "online": bool(self.online),
            "print_status": "OFFLINE" if not self.online else self.state.gcode_state,
            "nozzle_diameter": float(self.nozzle_diameter),
        }

    def build_cloud_push_status(self):
        """Build authentic cloud `push_status` payload with `net.info` LAN IP & sensor fidelity."""
        pkt = self.state.build_push_status()
        p = pkt["print"]
        caps = printer_specs.printer_capabilities_for_model(self.model)
        if not caps.get("chamber_sensor", True):
            # Real P1/A1 firmware lacks a chamber thermistor and emits hardcoded 5°C placeholder
            p["chamber_temper"] = 5.0
        if self.lan_ip:
            p["net"] = {
                "conf": 16,
                "info": [
                    {"ip": _le_ipv4_int(self.lan_ip), "mask": _le_ipv4_int("255.255.255.0")},
                ],
            }
        return pkt


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class VirtualBambuCloud:
    """Reusable local Virtual Bambu Cloud (HTTP bind API + multi-device TLS MQTT broker)."""

    def __init__(
        self,
        uid="900001234",
        access_token="sim_cloud_token_default_01",
        cert_dir=None,
        http_host="127.0.0.1",
        http_port=0,
        mqtt_host="127.0.0.1",
        mqtt_port=0,
    ):
        self.uid = str(uid)
        self.access_token = str(access_token)
        self.http_host = str(http_host)
        self.http_port_req = int(http_port)
        self.mqtt_host = str(mqtt_host)
        self.mqtt_port_req = int(mqtt_port)

        self._owns_cert_dir = cert_dir is None
        self.cert_dir = Path(cert_dir) if cert_dir else Path(tempfile.mkdtemp(prefix="bam-vcloud-certs-"))
        self.ca_cert_path, self.server_cert_path, self.server_key_path = vp.ensure_sim_certs(
            self.cert_dir, "virtual-bambu-cloud", san_ips=("127.0.0.1",),
        )

        self._lock = threading.RLock()
        self._devices = {}          # serial -> VirtualCloudDevice
        self._next_ip_octet = 10
        self._next_serial_idx = 1

        # HTTP bind server state
        self._httpd = None
        self._http_thread = None
        self.http_port = None

        # Async TLS MQTT broker state
        self._loop = None
        self._loop_thread = None
        self._mqtt_server = None
        self.mqtt_port = None
        self._started = False
        self._subscriptions = {}    # writer -> set(serials)
        self._writers = set()       # connected authenticated writers
        self._bind_requests = 0
        self._auth_expired = False
        self._mqtt_connect_count = 0
        self._mqtt_connack_rejects = 0
        self._mqtt_pushall_count = 0

    @property
    def api_url(self):
        return f"http://{self.http_host}:{self.http_port}"

    @property
    def mqtt_address(self):
        return (self.mqtt_host, self.mqtt_port)

    def write_token_file(self, path):
        """Write a Bambu Cloud token JSON file matching `cloud/status_store.py` format."""
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            first_dev = next(iter(self._devices.values()), None)
        payload = {
            "access_token": self.access_token,
            "refresh_token": "sim_refresh_token_01",
            "expires_at": time.time() + 86400 * 30,
            "uid": self.uid,
            "dev_id": first_dev.serial if first_dev else "",
            "dev_name": first_dev.state.name if first_dev else "",
        }
        p.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.chmod(p, 0o600)
        return str(p)

    def env_vars(self, token_path=None):
        """Return environment variable overrides routing `bambu_cloud` to this local server."""
        env = {
            "BAM_CLOUD_API_URL": self.api_url,
            "BAM_CLOUD_MQTT_HOST": self.mqtt_host,
            "BAM_CLOUD_MQTT_PORT": str(self.mqtt_port),
            "SSL_CERT_FILE": str(self.ca_cert_path),
        }
        if token_path is not None:
            env["BAMBU_CLOUD_TOKEN"] = str(token_path)
        return env

    def _ssl_context(self):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(self.server_cert_path), str(self.server_key_path))
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx

    # ------------------------------------------------------------------ Fleet API
    def add_printer(
        self,
        model,
        serial=None,
        name=None,
        ams_preset=None,
        ams_units=None,
        nozzle_rack=None,
        access_code=None,
        online=True,
        lan_ip=None,
        nozzle_diameter=0.4,
        dev_product_name=None,
        dev_model_name=None,
        camera_mode=None,
        camera_fps=6.0,
    ):
        """Register a virtual printer in the cloud fleet (safe before or after `start()`)."""
        norm_model = printer_specs.normalize_printer_model(model)
        if norm_model not in CLOUD_MODEL_METADATA:
            raise ValueError(f"unsupported virtual cloud model: {model!r}")
        default_prod, default_code = CLOUD_MODEL_METADATA[norm_model]
        spec = vp.MODEL_SPECS[norm_model]
        with self._lock:
            idx = self._next_serial_idx
            self._next_serial_idx += 1
            eff_serial = serial or f"{spec['serial_prefix']}00S{idx:09d}"
            eff_code = str(access_code or f"{10000000 + idx * 111:08d}")
            eff_name = name or f"Cloud {default_prod}"
            if lan_ip is None:
                octet = self._next_ip_octet
                self._next_ip_octet += 1
                lan_ip = f"10.99.{(octet // 250) % 250}.{(octet % 250) + 1}"

        st = vp.VirtualPrinterState(
            model=norm_model,
            ams_preset=ams_preset,
            serial=eff_serial,
            name=eff_name,
            access_code=eff_code,
        )
        if ams_units is not None:
            st.ams_units = copy.deepcopy(ams_units)
        if nozzle_rack is not None:
            st.nozzle_rack = copy.deepcopy(nozzle_rack)
        st.offline = not bool(online)

        dev = VirtualCloudDevice(
            serial=eff_serial,
            model=norm_model,
            dev_product_name=default_prod if dev_product_name is None else str(dev_product_name),
            dev_model_name=default_code if dev_model_name is None else str(dev_model_name),
            state=st,
            lan_ip=lan_ip,
            online=bool(online),
            nozzle_diameter=float(nozzle_diameter),
            camera_mode=camera_mode,
        )
        with self._lock:
            self._devices[eff_serial] = dev

        if self._started and camera_mode:
            self._start_camera_for_device(dev, camera_fps=camera_fps)
        return dev

    def get_device(self, serial):
        with self._lock:
            return self._devices.get(str(serial))

    def remove_printer(self, serial):
        """Unbind a printer from the cloud fleet and clean up any loopback camera server."""
        s = str(serial)
        with self._lock:
            dev = self._devices.pop(s, None)
        if dev is None:
            return None
        dev.state.stop_print_simulation()
        if dev._camera_printer is not None and self._loop is not None:
            fut = asyncio.run_coroutine_threadsafe(dev._camera_printer.stop(), self._loop)
            try:
                fut.result(timeout=3.0)
            except Exception:
                pass
            dev._camera_printer = None
        return dev

    def set_online(self, serial, online, broadcast=True):
        """Toggle a device's online/offline state and optionally notify subscribed MQTT clients."""
        s = str(serial)
        with self._lock:
            dev = self._devices.get(s)
            if dev is None:
                raise KeyError(f"unknown cloud device serial: {serial!r}")
            dev.online = bool(online)
            dev.state.offline = not bool(online)
        if broadcast and self._started and self._loop is not None:
            if dev.online:
                payload = dev.build_cloud_push_status()
            else:
                payload = {"print": {"command": "push_status", "gcode_state": "OFFLINE"}}
            fut = asyncio.run_coroutine_threadsafe(self._broadcast(s, payload), self._loop)
            try:
                fut.result(timeout=3.0)
            except Exception:
                pass

    def rotate_access_code(self, serial, new_code):
        """Rotate a device's cloud `dev_access_code` (and underlying LAN/camera access code)."""
        s = str(serial)
        with self._lock:
            dev = self._devices.get(s)
            if dev is None:
                raise KeyError(f"unknown cloud device serial: {serial!r}")
            dev.state.access_code = str(new_code)
            return dev.state.access_code

    # ------------------------------------------------------------------ Chaos Fault Injection Hooks
    def set_auth_expired(self, expired=True):
        """Simulate an expired cloud OAuth token (HTTP 401 on /user/bind + MQTT CONNACK(4))."""
        with self._lock:
            self._auth_expired = bool(expired)
            return self._auth_expired

    def _is_auth_expired(self):
        with self._lock:
            return bool(self._auth_expired)

    def drop_all_mqtt_clients(self):
        """Hard-reset all active Cloud MQTT TLS sockets to simulate a mid-print network/broker drop."""
        if not self._started or self._loop is None:
            return 0

        async def _drop():
            writers = list(self._writers)
            count = len(writers)
            self._writers.clear()
            self._subscriptions.clear()
            for w in writers:
                try:
                    raw_sock = w.get_extra_info("socket")
                    if raw_sock is not None:
                        try:
                            raw_sock.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                    if w.transport is not None:
                        w.transport.abort()
                    else:
                        w.close()
                except Exception:
                    pass
            return count

        fut = asyncio.run_coroutine_threadsafe(_drop(), self._loop)
        try:
            return int(fut.result(timeout=3.0))
        except Exception:
            return 0

    def set_printer_lan_ip(self, serial, new_ip, broadcast=True):
        """Simulate DHCP LAN IP rotation by updating `dev.lan_ip` and emitting a `net.info` MQTT delta."""
        s = str(serial)
        ip_str = str(new_ip).strip()
        with self._lock:
            dev = self._devices.get(s)
            if dev is None:
                raise KeyError(f"unknown cloud device serial: {serial!r}")
            dev.lan_ip = ip_str
        if broadcast and self._started and self._loop is not None:
            delta = {
                "print": {
                    "command": "push_status",
                    "net": {
                        "conf": 16,
                        "info": [
                            {"ip": _le_ipv4_int(ip_str), "mask": _le_ipv4_int("255.255.255.0")},
                        ],
                    },
                }
            }
            fut = asyncio.run_coroutine_threadsafe(self._broadcast(s, delta), self._loop)
            fut.result(timeout=3.0)
        return ip_str

    def inject_raw_mqtt_delta(self, serial, raw_print_dict):
        """Broadcast an arbitrary raw `print` delta packet verbatim to subscribers of `serial`."""
        s = str(serial)
        with self._lock:
            if s not in self._devices:
                raise KeyError(f"unknown cloud device serial: {serial!r}")
        if not self._started or self._loop is None:
            return False
        payload = {"print": copy.deepcopy(raw_print_dict)}
        fut = asyncio.run_coroutine_threadsafe(self._broadcast(s, payload), self._loop)
        fut.result(timeout=3.0)
        return True

    def broadcast_push_status(self, serial):
        """Broadcast the device's current full `build_cloud_push_status()` payload to subscribers."""
        s = str(serial)
        with self._lock:
            dev = self._devices.get(s)
            if dev is None:
                raise KeyError(f"unknown cloud device serial: {serial!r}")
            payload = dev.build_cloud_push_status()
        if not self._started or self._loop is None:
            return False
        fut = asyncio.run_coroutine_threadsafe(self._broadcast(s, payload), self._loop)
        fut.result(timeout=3.0)
        return True

    def _start_camera_for_device(self, dev, camera_fps=6.0):
        mode = str(dev.camera_mode or "").strip().lower()
        if mode not in ("tls_jpeg", "rtsps") or self._loop is None:
            return None

        async def _launch():
            cam_p = vp.VirtualBambuPrinter(
                dev.state,
                self.server_cert_path,
                self.server_key_path,
                bind_ip="127.0.0.1",
                mqtt_port=None,
                bind_plain_port=None,
                bind_tls_port=None,
                ftps_port=None,
                camera_tls_port=0 if mode == "tls_jpeg" else None,
                camera_rtsps_port=0 if mode == "rtsps" else None,
                camera_fps=camera_fps,
                enable_ssdp=False,
            )
            await cam_p.start()
            dev._camera_printer = cam_p
            dev.camera_port = cam_p.actual_ports["camera_tls" if mode == "tls_jpeg" else "camera_rtsps"]
            return dev.camera_port

        fut = asyncio.run_coroutine_threadsafe(_launch(), self._loop)
        return fut.result(timeout=5.0)

    # ------------------------------------------------------------------ HTTP Bind Server
    def _make_http_handler(self):
        cloud = self

        class _BindHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _send_json(self, code, obj):
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                if path != "/v1/iot-service/api/user/bind":
                    self._send_json(404, {"message": "not found"})
                    return
                auth = str(self.headers.get("Authorization") or "").strip()
                expected = f"Bearer {cloud.access_token}"
                if cloud._is_auth_expired():
                    self._send_json(401, {"message": "token expired"})
                    return
                if auth != expected:
                    self._send_json(401, {"message": "unauthorized"})
                    return
                with cloud._lock:
                    cloud._bind_requests += 1
                    devices = [d.bind_record() for d in cloud._devices.values()]
                self._send_json(200, {"message": "success", "devices": devices})

        return _BindHandler

    # ------------------------------------------------------------------ Async TLS MQTT Broker
    async def _broadcast(self, serial, payload):
        pkt = vp._mqtt_publish_packet(f"device/{serial}/report", payload)
        dead = []
        for writer in list(self._writers):
            subs = self._subscriptions.get(writer)
            if not subs or serial not in subs:
                continue
            try:
                writer.write(pkt)
                await writer.drain()
            except Exception:
                dead.append(writer)
        for w in dead:
            self._writers.discard(w)
            self._subscriptions.pop(w, None)

    async def _handle_mqtt_client(self, reader, writer):
        authed = False
        self._subscriptions[writer] = set()
        expected_user = f"u_{self.uid}"
        try:
            while True:
                b0, payload = await vp._read_mqtt_packet(reader)
                ptype = b0 >> 4
                if ptype == 1:  # CONNECT
                    user, pwd = vp._parse_connect_credentials(payload)
                    if not self._is_auth_expired() and user == expected_user and pwd == self.access_token:
                        authed = True
                        with self._lock:
                            self._mqtt_connect_count += 1
                        self._writers.add(writer)
                        writer.write(b"\x20\x02\x00\x00")  # CONNACK accepted
                        await writer.drain()
                    else:
                        with self._lock:
                            self._mqtt_connack_rejects += 1
                        writer.write(b"\x20\x02\x00\x04")  # CONNACK bad credentials
                        await writer.drain()
                        break
                elif not authed:
                    break
                elif ptype == 8:  # SUBSCRIBE
                    pid, topics = _parse_topic_list(payload, has_qos=True)
                    writer.write(b"\x90" + vp._encode_varint(2 + len(topics)) + pid + (b"\x00" * len(topics)))
                    for topic in topics:
                        parts = topic.split("/")
                        if len(parts) >= 3 and parts[0] == "device" and parts[2] == "report":
                            serial = parts[1].strip()
                            self._subscriptions[writer].add(serial)
                            dev = self.get_device(serial)
                            if dev is not None and dev.online:
                                writer.write(
                                    vp._mqtt_publish_packet(
                                        f"device/{serial}/report",
                                        dev.build_cloud_push_status(),
                                    )
                                )
                    await writer.drain()
                elif ptype == 10:  # UNSUBSCRIBE
                    pid, topics = _parse_topic_list(payload, has_qos=False)
                    for topic in topics:
                        parts = topic.split("/")
                        if len(parts) >= 3 and parts[0] == "device" and parts[2] == "report":
                            self._subscriptions[writer].discard(parts[1].strip())
                    writer.write(b"\xb0\x02" + pid)  # UNSUBACK
                    await writer.drain()
                elif ptype == 12:  # PINGREQ
                    writer.write(b"\xd0\x00")
                    await writer.drain()
                elif ptype == 3:  # PUBLISH
                    if len(payload) < 2:
                        continue
                    tlen = struct.unpack("!H", payload[:2])[0]
                    topic = payload[2:2 + tlen].decode("utf-8", "replace")
                    idx = 2 + tlen
                    qos = (b0 >> 1) & 0x03
                    if qos > 0:
                        pid = payload[idx:idx + 2]
                        idx += 2
                        writer.write(b"\x40\x02" + pid)  # PUBACK
                    body = payload[idx:].decode("utf-8", "replace")
                    try:
                        msg = json.loads(body)
                    except ValueError:
                        msg = {}
                    parts = topic.split("/")
                    if len(parts) >= 3 and parts[0] == "device" and parts[2] == "request":
                        serial = parts[1].strip()
                        dev = self.get_device(serial)
                        if dev is None or not dev.online:
                            continue
                        if isinstance(msg.get("pushing"), dict) and msg["pushing"].get("command") == "pushall":
                            with self._lock:
                                self._mqtt_pushall_count += 1
                        resp = dev.state.handle_command(msg)
                        if resp is not None:
                            if isinstance(resp.get("print"), dict) and resp["print"].get("command") == "push_status":
                                resp = dev.build_cloud_push_status()
                            await self._broadcast(serial, resp)
                elif ptype == 14:  # DISCONNECT
                    break
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            self._writers.discard(writer)
            self._subscriptions.pop(writer, None)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    # ------------------------------------------------------------------ Lifecycle
    def start(self):
        if self._started:
            return self
        # 1. Start HTTP /v1/iot-service/api/user/bind server
        self._httpd = _QuietThreadingHTTPServer((self.http_host, self.http_port_req), self._make_http_handler())
        self.http_port = self._httpd.server_address[1]
        self._http_thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="virtual-bambu-cloud-http",
            daemon=True,
        )
        self._http_thread.start()

        # 2. Start asyncio TLS MQTT broker in a dedicated daemon thread
        ready_ev = threading.Event()
        err_holder = []

        def _loop_runner():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            try:
                srv = loop.run_until_complete(
                    asyncio.start_server(
                        self._handle_mqtt_client,
                        host=self.mqtt_host,
                        port=self.mqtt_port_req,
                        ssl=self._ssl_context(),
                    )
                )
                self._mqtt_server = srv
                self.mqtt_port = srv.sockets[0].getsockname()[1]
                ready_ev.set()
                loop.run_forever()
            except Exception as e:
                err_holder.append(e)
                ready_ev.set()
            finally:
                try:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                except Exception:
                    pass
                loop.close()

        self._loop_thread = threading.Thread(
            target=_loop_runner,
            name="virtual-bambu-cloud-mqtt",
            daemon=True,
        )
        self._loop_thread.start()
        ready_ev.wait(timeout=10.0)
        if err_holder:
            self.stop()
            raise err_holder[0]
        self._started = True

        # Start any cameras requested prior to start()
        with self._lock:
            cam_devs = [d for d in self._devices.values() if d.camera_mode]
        for dev in cam_devs:
            self._start_camera_for_device(dev)
        return self

    def stop(self):
        self._started = False
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None
        if self._http_thread is not None and self._http_thread.is_alive():
            self._http_thread.join(timeout=3.0)
        self._http_thread = None

        with self._lock:
            devs = list(self._devices.values())
        for d in devs:
            d.state.stop_print_simulation()

        if self._loop is not None and self._loop.is_running():
            async def _shutdown():
                for d in devs:
                    if d._camera_printer is not None:
                        try:
                            await d._camera_printer.stop()
                        except Exception:
                            pass
                        d._camera_printer = None
                for w in list(self._writers):
                    try:
                        w.close()
                    except Exception:
                        pass
                self._writers.clear()
                self._subscriptions.clear()
                if self._mqtt_server is not None:
                    self._mqtt_server.close()
                    try:
                        await self._mqtt_server.wait_closed()
                    except Exception:
                        pass
                    self._mqtt_server = None

            fut = asyncio.run_coroutine_threadsafe(_shutdown(), self._loop)
            try:
                fut.result(timeout=5.0)
            except Exception:
                pass
            if self._loop.is_running():
                try:
                    self._loop.call_soon_threadsafe(self._loop.stop)
                except RuntimeError:
                    pass

        if self._loop_thread is not None and self._loop_thread.is_alive():
            self._loop_thread.join(timeout=3.0)
        self._loop_thread = None
        self._loop = None

        if self._owns_cert_dir and self.cert_dir.exists():
            shutil.rmtree(self.cert_dir, ignore_errors=True)

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        return False
