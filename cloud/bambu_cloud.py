#!/usr/bin/python3
"""Live printer status from Bambu's cloud, read-only, with the owner's own account.

  bambu_cloud.py login     interactive, run by the owner: email, password, emailed code -> token file (0600)
  bambu_cloud.py watch     service: subscribe to the printer's report on Bambu's cloud MQTT, merge the deltas,
                           write STATUS_FILE; asks for a full report ("pushall") on connect and every 5 min
  bambu_cloud.py check     prints whether a token exists, its expiry, and the status file's age (no secrets)

Only standard library: a minimal MQTT 3.1.1 client (QoS 0) over TLS. Nothing here sends the printer a command;
the one message published is the documented full-status request. Actions stay on the official app (bsgui).

Never prints the token, the user id or the printer serial.
"""
import copy, getpass, ipaddress, json, os, socket, ssl, struct, sys, threading, time, urllib.error, urllib.parse, urllib.request, uuid

try:
    from . import status_store
except ImportError:
    _HERE = os.path.dirname(os.path.abspath(__file__))
    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)
    import status_store  # noqa: E402

HOME = os.path.expanduser("~")
_DEFAULT_TOKEN_FILE = status_store.token_file()
_DEFAULT_STATUS_FILE = status_store.status_file()
_DEFAULT_PUSHALL_TRIGGER = status_store.pushall_trigger_file(_DEFAULT_STATUS_FILE)
TOKEN_FILE = _DEFAULT_TOKEN_FILE
STATUS_FILE = _DEFAULT_STATUS_FILE
PUSHALL_TRIGGER = _DEFAULT_PUSHALL_TRIGGER


def _token_path():
    return TOKEN_FILE if TOKEN_FILE != _DEFAULT_TOKEN_FILE else status_store.token_file()


def _status_path():
    return STATUS_FILE if STATUS_FILE != _DEFAULT_STATUS_FILE else status_store.status_file()


def _pushall_path():
    if PUSHALL_TRIGGER != _DEFAULT_PUSHALL_TRIGGER:
        return PUSHALL_TRIGGER
    return status_store.pushall_trigger_file(_status_path())
API = "https://api.bambulab.com"
MQTT_HOST, MQTT_PORT = "us.mqtt.bambulab.com", 8883
UA = "bambu-printer-status/1.0 (read-only monitor)"
PUSHALL_EVERY_S = 300
PUSHALL_MIN_GAP_S = 2
KEEPALIVE_S = 60
URGENT_KEYS = ("gcode_state", "lights_report", "spd_lvl", "nozzle_target_temper", "bed_target_temper", "ams")


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


# ------------------------------------------------------------------ HTTP (login)
def api(method, path, body=None, token=None, base=API):
    h = {"Content-Type": "application/json", "User-Agent": UA}
    if token:
        h["Authorization"] = "Bearer " + token
    r = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                               headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=30) as f:
            return f.status, json.loads(f.read() or b"{}"), f.headers
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw), e.headers
        except ValueError:
            return e.code, {"error": raw[:200].decode("utf-8", "replace")}, e.headers


def _unique_tmp(path):
    return "%s.tmp.%d.%d.%s" % (path, os.getpid(), threading.get_ident(), uuid.uuid4().hex[:8])


def save_token(d):
    path = _token_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = _unique_tmp(path)
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(d, f)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise


def load_token(token_path=None):
    return status_store.load_token(token_path or _token_path())


def _normalize_model_name(raw_model):
    try:
        from bambu_core import printer_specs
        return printer_specs.normalize_printer_model(raw_model) or ""
    except Exception:
        return str(raw_model or "").strip().upper()


def fetch_bound_devices(token_path=None, timeout=15.0):
    """Fetch bound printers from Bambu Cloud `/v1/iot-service/api/user/bind`.

    Returns `(uid, devices)` on success (HTTP 200), or `(None, None)` when no cloud
    token is present or the request fails. Never logs tokens or access codes.
    """
    try:
        tok_data = load_token(token_path)
    except (OSError, ValueError):
        return None, None
    token = str((tok_data or {}).get("access_token") or "").strip()
    if not token:
        return None, None
    uid = str((tok_data or {}).get("uid") or "").strip() or None
    req = urllib.request.Request(
        API + "/v1/iot-service/api/user/bind",
        headers={"Content-Type": "application/json", "User-Agent": UA, "Authorization": "Bearer " + token},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None, None
            payload = json.loads(resp.read() or b"{}")
    except Exception:
        return None, None
    raw_devs = payload.get("devices") if isinstance(payload, dict) else None
    if not isinstance(raw_devs, list):
        return None, None
    out = []
    for d in raw_devs:
        if not isinstance(d, dict):
            continue
        dev_id = str(d.get("dev_id") or "").strip()
        if not dev_id:
            continue
        prod = str(d.get("dev_product_name") or "").strip()
        mcode = str(d.get("dev_model_name") or "").strip()
        norm_model = _normalize_model_name(prod) or _normalize_model_name(mcode) or "P1S"
        name = str(d.get("name") or prod or norm_model).strip()
        out.append({
            "dev_id": dev_id,
            "name": name,
            "model": norm_model,
            "dev_product_name": prod,
            "dev_model_name": mcode,
            "online": bool(d.get("online")),
            "print_status": str(d.get("print_status") or "").strip(),
            "nozzle_diameter": d.get("nozzle_diameter"),
            "dev_access_code": str(d.get("dev_access_code") or "").strip(),
        })
    return uid, out


def extract_lan_ip_from_print(raw_print):
    """Extract a printer's private LAN IPv4 address from a Bambu MQTT `print` payload, or None."""
    if not isinstance(raw_print, dict):
        return None
    net = raw_print.get("net")
    if isinstance(net, dict):
        infos = net.get("info")
        if isinstance(infos, list):
            for item in infos:
                if not isinstance(item, dict):
                    continue
                raw_ip = item.get("ip")
                if raw_ip is None or isinstance(raw_ip, bool):
                    continue
                cand = None
                if isinstance(raw_ip, int) and raw_ip > 0:
                    try:
                        cand = socket.inet_ntoa(struct.pack("<I", raw_ip & 0xFFFFFFFF))
                    except (OSError, struct.error):
                        cand = None
                elif isinstance(raw_ip, str) and raw_ip.strip():
                    s = raw_ip.strip()
                    if s.isdigit() and int(s) > 0:
                        try:
                            cand = socket.inet_ntoa(struct.pack("<I", int(s) & 0xFFFFFFFF))
                        except (OSError, struct.error):
                            cand = None
                    else:
                        cand = s
                if cand:
                    try:
                        addr = ipaddress.IPv4Address(cand)
                        if addr.is_private and not addr.is_loopback and not addr.is_unspecified:
                            return str(addr)
                    except ValueError:
                        continue
    ipcam = raw_print.get("ipcam")
    if isinstance(ipcam, dict):
        rtsp_url = str(ipcam.get("rtsp_url") or "").strip()
        if rtsp_url:
            try:
                host = urllib.parse.urlsplit(rtsp_url).hostname or ""
                addr = ipaddress.IPv4Address(host)
                if addr.is_private and not addr.is_loopback and not addr.is_unspecified:
                    return str(addr)
            except ValueError:
                pass
    return None


def login():
    email = input("Bambu account email: ").strip()
    pw = getpass.getpass("Bambu password (not shown): ")
    code, r, hdr = api("POST", "/v1/user-service/user/login", {"account": email, "password": pw, "apiError": ""})
    pw = None
    tok = r.get("accessToken")
    if not tok and r.get("loginType") == "verifyCode":
        api("POST", "/v1/user-service/user/sendemail/code", {"email": email, "type": "codeLogin"})
        c = input("Code from the email Bambu just sent: ").strip()
        code, r, hdr = api("POST", "/v1/user-service/user/login", {"account": email, "code": c})
        tok = r.get("accessToken")
    elif not tok and r.get("loginType") == "tfa":
        c = input("Code from your authenticator app: ").strip()
        code, r2, hdr = api("POST", "/api/sign-in/tfa", {"tfaKey": r.get("tfaKey"), "tfaCode": c},
                            base="https://bambulab.com")
        cookie = hdr.get("Set-Cookie") or "" if hdr else ""
        tok = next((p.split("=", 1)[1] for p in cookie.replace(",", ";").split(";")
                    if p.strip().startswith("token=")), None)
        r = r2
    if not tok:
        sys.exit("login failed: HTTP %s %s" % (code, {k: v for k, v in r.items() if k in ("error", "code", "loginType")}))
    _, pref, _ = api("GET", "/v1/design-user-service/my/preference", token=tok)
    _, bind, _ = api("GET", "/v1/iot-service/api/user/bind", token=tok)
    devs = bind.get("devices") or []
    if not pref.get("uid") or not devs:
        sys.exit("signed in, but could not read the account id or printer list")
    dev = devs[0] if len(devs) == 1 else next((d for d in devs if "P1S" in (d.get("dev_product_name") or "")), devs[0])
    expires = time.time() + int(r.get("expiresIn") or 90 * 86400)
    save_token({"access_token": tok, "refresh_token": r.get("refreshToken"), "expires_at": expires,
                "uid": pref["uid"], "dev_id": dev["dev_id"], "dev_name": dev.get("name")})
    print("Signed in. Printer '%s' (%s). Token saved to %s, valid until %s."
          % (dev.get("name"), dev.get("dev_product_name"), _token_path(), time.strftime("%Y-%m-%d", time.localtime(expires))))


# ------------------------------------------------------------------ minimal MQTT 3.1.1
def _len(n):
    out = bytearray()
    while True:
        b, n = n % 128, n // 128
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _str(s):
    b = s.encode()
    return struct.pack("!H", len(b)) + b


def pkt_connect(client_id, user, pw, keepalive=KEEPALIVE_S):
    var = _str("MQTT") + bytes([4, 0xC2]) + struct.pack("!H", keepalive)      # 3.1.1, user+pass+clean session
    pay = _str(client_id) + _str(user) + _str(pw)
    return bytes([0x10]) + _len(len(var) + len(pay)) + var + pay


def pkt_subscribe(pid, topic):
    body = struct.pack("!H", pid) + _str(topic) + bytes([0])
    return bytes([0x82]) + _len(len(body)) + body


def pkt_publish(topic, payload):
    body = _str(topic) + payload
    return bytes([0x30]) + _len(len(body)) + body


PINGREQ = bytes([0xC0, 0])
MAX_MQTT_PACKET_BYTES = 4 * 1024 * 1024
PING_TIMEOUT_S = 15.0


class MqttFramingError(ConnectionError):
    """Raised on malformed MQTT 3.1.1 varint or oversized packet payload."""


class MqttPacketReader:
    """Incremental MQTT 3.1.1 packet reader that preserves partial bytes across socket.timeout."""

    def __init__(self, max_packet_bytes=MAX_MQTT_PACKET_BYTES):
        self.max_packet_bytes = int(max_packet_bytes)
        self._buf = bytearray()

    def clear(self):
        self._buf.clear()

    def _try_pop(self):
        buf = self._buf
        if len(buf) < 2:
            return None
        h = buf[0]
        mult = 1
        n = 0
        idx = 1
        while True:
            if idx >= len(buf):
                return None
            b = buf[idx]
            idx += 1
            n += (b & 0x7F) * mult
            if n > self.max_packet_bytes:
                raise MqttFramingError("MQTT packet payload %d exceeds limit %d" % (n, self.max_packet_bytes))
            if not (b & 0x80):
                break
            if idx >= 5:
                raise MqttFramingError("MQTT remaining length exceeds 4 bytes")
            mult *= 128
        total = idx + n
        if len(buf) < total:
            return None
        body = bytes(buf[idx:total])
        del buf[:total]
        return h >> 4, h & 0x0F, body

    def read_packet(self, sock, recv_size=65536):
        """Return next (type, flags, body); preserves partial bytes across socket.timeout."""
        while True:
            pkt = self._try_pop()
            if pkt is not None:
                return pkt
            chunk = sock.recv(recv_size)
            if not chunk:
                raise ConnectionError("broker closed the connection")
            self._buf.extend(chunk)


def read_packet(sock, max_packet_bytes=MAX_MQTT_PACKET_BYTES):
    """(type, flags, body) — blocks; raises on EOF or framing violation."""
    h = _recv(sock, 1)[0]
    mult, n, count = 1, 0, 0
    while True:
        b = _recv(sock, 1)[0]
        count += 1
        n += (b & 0x7F) * mult
        if n > max_packet_bytes:
            raise MqttFramingError("MQTT packet payload %d exceeds limit %d" % (n, max_packet_bytes))
        if not (b & 0x80):
            break
        if count >= 4:
            raise MqttFramingError("MQTT remaining length exceeds 4 bytes")
        mult *= 128
    return h >> 4, h & 0x0F, _recv(sock, n) if n else b""


def _recv(sock, n):
    buf = bytearray()
    while len(buf) < n:
        c = sock.recv(n - len(buf))
        if not c:
            raise ConnectionError("broker closed the connection")
        buf.extend(c)
    return bytes(buf)


def parse_publish(flags, body):
    if len(body) < 2:
        raise MqttFramingError("MQTT PUBLISH body truncated")
    tl = struct.unpack("!H", body[:2])[0]
    if 2 + tl > len(body):
        raise MqttFramingError("MQTT PUBLISH topic length %d exceeds body %d" % (tl, len(body)))
    topic = body[2:2 + tl].decode("utf-8", "replace")
    i = 2 + tl + (2 if (flags >> 1) & 3 else 0)
    return topic, body[i:]


# ------------------------------------------------------------------ status merge
def merge(base, delta):
    """Deep-merge a report delta. Lists of dicts carrying "id" merge element-wise by id (AMS units, trays)."""
    for k, v in delta.items():
        b = base.get(k)
        if isinstance(v, dict) and isinstance(b, dict):
            merge(b, v)
        elif (isinstance(v, list) and isinstance(b, list) and v and all(isinstance(x, dict) and "id" in x for x in v)
              and all(isinstance(x, dict) and "id" in x for x in b)):
            by = {x["id"]: x for x in b}
            for x in v:
                if x["id"] in by:
                    merge(by[x["id"]], x)
                else:
                    b.append(x)
        else:
            base[k] = v
    return base


def consume_pushall_trigger(now, last_push, trigger_file=None, min_gap=PUSHALL_MIN_GAP_S):
    """Return True and clear trigger_file when a client asked for an immediate full report."""
    path = trigger_file or _pushall_path()
    if now - last_push < min_gap or not os.path.exists(path):
        return False
    try:
        os.unlink(path)
    except OSError:
        pass
    return True


def write_status(state):
    path = _status_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = _unique_tmp(path)
    try:
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise


def watch():
    backoff = 5
    while True:
        try:
            t = load_token()
        except (OSError, ValueError):
            write_status({"connected": False, "error": "no token: run bambu_cloud.py login", "at": time.time()})
            log("no token at %s; run: bambu_cloud.py login" % _token_path())
            time.sleep(300)
            continue
        dev = t.get("dev_id")
        state = {
            "connected": False,
            "device_id": dev,
            "print": {},
            "at": time.time(),
            "token_expires_at": t.get("expires_at"),
        }
        sock = None
        try:
            raw = socket.create_connection((MQTT_HOST, MQTT_PORT), timeout=30)
            try:
                sock = ssl.create_default_context().wrap_socket(raw, server_hostname=MQTT_HOST)
            except Exception:
                try:
                    raw.close()
                except OSError:
                    pass
                raise
            reader = MqttPacketReader()
            sock.sendall(pkt_connect("bpstatus-%d" % os.getpid(), "u_%s" % t["uid"], t["access_token"]))
            typ, _, body = reader.read_packet(sock)
            if typ != 2 or len(body) < 2 or body[1] != 0:
                rc = body[1] if typ == 2 and len(body) > 1 else None
                why = {4: "bad user name or password (token expired? run login)", 5: "not authorised"}.get(rc, rc)
                write_status({"connected": False, "device_id": dev, "error": "broker refused: %s" % why, "at": time.time()})
                log("broker refused connection:", why)
                time.sleep(600 if rc in (4, 5) else backoff)
                continue
            dev = t["dev_id"]
            state["device_id"] = dev
            sock.sendall(pkt_subscribe(1, "device/%s/report" % dev))
            pushall = json.dumps({"pushing": {"sequence_id": "0", "command": "pushall", "version": 1,
                                              "push_target": 1}}).encode()
            sock.sendall(pkt_publish("device/%s/request" % dev, pushall))
            log("connected; subscribed; full report requested")
            state["connected"], backoff = True, 5
            last_push = last_ping = time.monotonic()
            ping_sent_at = None
            last_write = None
            dirty = False
            sock.settimeout(1.0)
            while True:
                now_mono = time.monotonic()
                if ping_sent_at is not None and (now_mono - ping_sent_at) >= PING_TIMEOUT_S:
                    raise ConnectionError("MQTT PINGRESP timeout")
                if now_mono - last_push > PUSHALL_EVERY_S or consume_pushall_trigger(now_mono, last_push):
                    sock.sendall(pkt_publish("device/%s/request" % dev, pushall))
                    last_push = now_mono
                if ping_sent_at is None and now_mono - last_ping > KEEPALIVE_S / 2:
                    sock.sendall(PINGREQ)
                    last_ping = now_mono
                    ping_sent_at = now_mono
                if dirty and (last_write is None or now_mono - last_write >= 1.0):
                    write_status(state)
                    last_write = now_mono
                    dirty = False
                try:
                    typ, flags, body = reader.read_packet(sock)
                except socket.timeout:
                    continue
                if typ == 13:
                    ping_sent_at = None
                    continue
                if typ != 3:
                    continue
                _, payload = parse_publish(flags, body)
                try:
                    msg = json.loads(payload)
                except ValueError:
                    continue
                if isinstance(msg.get("print"), dict):
                    p = msg["print"]
                    merge(state["print"], p)
                    state["at"] = time.time()
                    dirty = True
                    now_write = time.monotonic()
                    if last_write is None or now_write - last_write >= 1.0 or any(k in p for k in URGENT_KEYS):
                        write_status(state)
                        last_write = now_write
                        dirty = False
        except (OSError, ConnectionError, ssl.SSLError) as e:
            write_status({"connected": False, "device_id": dev, "error": str(e)[:200], "at": time.time()})
            log("connection lost:", e, "; retrying in %ds" % backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, 300)
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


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
    """Normalize raw Bambu MQTT `push_status["print"]` into BamBuild's canonical printer status schema (SSOT)."""
    from bambu_core import printer_specs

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


class BambuCloudMqttHub:
    """Single TLS MQTT connection to Bambu Cloud tracking all bound printers on the account.

    Subscribes to `device/<serial>/report` for every configured serial, deep-merges
    telemetry deltas per device, extracts each printer's local LAN IP from `net.info`,
    and normalizes status through `cloud.lan_printer.normalize_push_status` (SSOT).
    """

    def __init__(self, token_path=None):
        self.token_path = token_path
        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._devices = {}         # serial -> {"model": str, "online_hint": bool}
        self._subscribed = set()   # serials subscribed on active socket
        self._raw_prints = {}      # serial -> merged print dict
        self._updated_at = {}      # serial -> unix ts
        self._lan_ips = {}         # serial -> private IPv4 str
        self._device_ready = {}    # serial -> threading.Event
        self._sock = None
        self._connected = False
        self._last_error = None
        self._pid_seq = 10
        self._thread = None

    def set_devices(self, devices):
        """Update tracked cloud devices (`{serial: model}` or `{serial: {model, online}}`)."""
        new_serials = []
        with self._lock:
            norm = {}
            for serial, meta in (devices or {}).items():
                s = str(serial or "").strip()
                if not s:
                    continue
                if isinstance(meta, dict):
                    model = str(meta.get("model") or "P1S")
                    online_hint = bool(meta.get("online", True))
                else:
                    model = str(meta or "P1S")
                    online_hint = True
                norm[s] = {"model": model, "online_hint": online_hint}
                if s not in self._device_ready:
                    self._device_ready[s] = threading.Event()
                if s not in self._devices:
                    new_serials.append(s)
            removed = [s for s in self._devices if s not in norm]
            for s in removed:
                self._raw_prints.pop(s, None)
                self._updated_at.pop(s, None)
                self._lan_ips.pop(s, None)
                self._device_ready.pop(s, None)
                self._subscribed.discard(s)
            self._devices = norm
            sock = self._sock if self._connected else None
            has_devices = bool(self._devices)
        if has_devices:
            self.start()
        if sock is not None and new_serials:
            self._subscribe_and_pushall(sock, new_serials)
        self._wake.set()

    def start(self):
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run_loop, name="bambu-cloud-mqtt-hub", daemon=True,
            )
            self._thread.start()

    def close(self):
        self._stop.set()
        self._wake.set()
        with self._lock:
            sock = self._sock
            self._sock = None
            self._connected = False
            self._subscribed.clear()
            for ev in self._device_ready.values():
                ev.set()
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)

    def _next_pid(self):
        with self._lock:
            self._pid_seq = (self._pid_seq % 60000) + 1
            return self._pid_seq

    def _subscribe_and_pushall(self, sock, serials):
        pushall = json.dumps({
            "pushing": {"sequence_id": "0", "command": "pushall", "version": 1, "push_target": 1}
        }).encode("utf-8")
        try:
            with self._send_lock:
                for serial in serials:
                    sock.sendall(pkt_subscribe(self._next_pid(), "device/%s/report" % serial))
                    sock.sendall(pkt_publish("device/%s/request" % serial, pushall))
                    with self._lock:
                        self._subscribed.add(serial)
        except OSError:
            pass

    def _handle_publish(self, topic, payload):
        parts = str(topic or "").split("/")
        if len(parts) < 3 or parts[0] != "device" or parts[2] != "report":
            return
        serial = parts[1].strip()
        if not serial:
            return
        try:
            msg = json.loads(payload.decode("utf-8", errors="replace"))
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        p = msg.get("print")
        if not isinstance(p, dict):
            return
        cmd = str(p.get("command") or "")
        if cmd not in ("push_status", "") and "gcode_state" not in p and "ams" not in p and "bed_temper" not in p:
            return
        if cmd != "push_status" and p.get("result") == "FAILED":
            return
        now_ts = time.time()
        with self._lock:
            if serial not in self._devices:
                return
            cur = self._raw_prints.setdefault(serial, {})
            merge(cur, p)
            self._updated_at[serial] = now_ts
            lan_ip = extract_lan_ip_from_print(cur)
            if lan_ip:
                self._lan_ips[serial] = lan_ip
            ev = self._device_ready.get(serial)
            if ev is not None:
                ev.set()

    def _run_loop(self):
        backoff = 2.0
        pushall = json.dumps({
            "pushing": {"sequence_id": "0", "command": "pushall", "version": 1, "push_target": 1}
        }).encode("utf-8")
        while not self._stop.is_set():
            with self._lock:
                serials = list(self._devices.keys())
            if not serials:
                self._wake.wait(timeout=2.0)
                self._wake.clear()
                continue
            try:
                tok = load_token(self.token_path)
            except (OSError, ValueError):
                with self._lock:
                    self._connected = False
                    self._last_error = "no Bambu Cloud token"
                self._stop.wait(15.0)
                continue
            uid = str((tok or {}).get("uid") or "").strip()
            access_token = str((tok or {}).get("access_token") or "").strip()
            if not uid or not access_token:
                with self._lock:
                    self._connected = False
                    self._last_error = "incomplete Bambu Cloud token"
                self._stop.wait(15.0)
                continue

            sock = None
            try:
                raw = socket.create_connection((MQTT_HOST, MQTT_PORT), timeout=15.0)
                try:
                    sock = ssl.create_default_context().wrap_socket(raw, server_hostname=MQTT_HOST)
                except Exception:
                    try:
                        raw.close()
                    except OSError:
                        pass
                    raise
                sock.settimeout(10.0)
                reader = MqttPacketReader()
                cid = "bambuild-cloud-%d-%d" % (os.getpid(), id(self) % 100000)
                sock.sendall(pkt_connect(cid, "u_%s" % uid, access_token, keepalive=KEEPALIVE_S))
                typ, _, body = reader.read_packet(sock)
                if typ != 2 or len(body) < 2 or body[1] != 0:
                    rc = body[1] if typ == 2 and len(body) > 1 else None
                    why = {4: "bad credentials (token expired?)", 5: "not authorised"}.get(rc, "rc=%s" % rc)
                    with self._lock:
                        self._connected = False
                        self._last_error = "cloud MQTT refused: %s" % why
                    try:
                        sock.close()
                    except OSError:
                        pass
                    self._stop.wait(60.0 if rc in (4, 5) else backoff)
                    backoff = min(backoff * 2.0, 60.0)
                    continue

                with self._lock:
                    self._sock = sock
                    self._connected = True
                    self._last_error = None
                    self._subscribed.clear()
                    init_serials = list(self._devices.keys())

                self._subscribe_and_pushall(sock, init_serials)
                backoff = 2.0
                last_push = last_ping = time.monotonic()
                ping_sent_at = None
                sock.settimeout(1.0)

                while not self._stop.is_set():
                    now_m = time.monotonic()
                    if ping_sent_at is not None and (now_m - ping_sent_at) >= PING_TIMEOUT_S:
                        raise ConnectionError("cloud MQTT PINGRESP timeout")
                    if ping_sent_at is None and (now_m - last_ping) >= (KEEPALIVE_S / 2.0):
                        with self._send_lock:
                            sock.sendall(PINGREQ)
                        last_ping = now_m
                        ping_sent_at = now_m
                    if now_m - last_push >= PUSHALL_EVERY_S:
                        with self._lock:
                            cur_serials = list(self._devices.keys())
                        with self._send_lock:
                            for s in cur_serials:
                                sock.sendall(pkt_publish("device/%s/request" % s, pushall))
                        last_push = now_m
                    try:
                        typ, flags, body = reader.read_packet(sock)
                    except socket.timeout:
                        continue
                    if typ == 13:
                        ping_sent_at = None
                        continue
                    if typ != 3:
                        continue
                    topic, payload = parse_publish(flags, body)
                    self._handle_publish(topic, payload)
            except Exception as e:
                with self._lock:
                    self._connected = False
                    self._sock = None
                    self._subscribed.clear()
                    self._last_error = str(e)[:200]
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                if not self._stop.is_set():
                    self._stop.wait(backoff)
                    backoff = min(backoff * 2.0, 60.0)

    def get_lan_ip(self, serial):
        with self._lock:
            return self._lan_ips.get(str(serial or "").strip())

    def get_status(self, serial, model="P1S", wait_initial_s=2.5, max_age_s=status_store.DEFAULT_FRESH_S):
        """Return canonical normalized status dict for a cloud-bound printer serial."""
        s = str(serial or "").strip()
        with self._lock:
            ev = self._device_ready.get(s)
            has_data = s in self._raw_prints and bool(self._raw_prints[s])
            online_hint = bool((self._devices.get(s) or {}).get("online_hint", True))
        if not has_data and online_hint and ev is not None and wait_initial_s > 0:
            ev.wait(timeout=wait_initial_s)
        with self._lock:
            raw = copy.deepcopy(self._raw_prints.get(s) or {})
            upd = self._updated_at.get(s)
            conn = bool(self._connected)
            err = self._last_error
            meta = self._devices.get(s) or {}
            eff_model = str(model or meta.get("model") or "P1S")
        now_ts = time.time()
        fresh = bool(upd is not None and (now_ts - upd) <= float(max_age_s))
        has_state = bool(raw.get("gcode_state"))
        is_connected = bool(conn and fresh and has_state)
        out = normalize_push_status(
            raw, model=eff_model, serial=s, connected=is_connected, updated_at=upd, now=now_ts,
        )
        if err and not is_connected:
            out["cloud_error"] = err
        return out


def check():
    try:
        t = load_token()
        print("token: present, expires", time.strftime("%Y-%m-%d", time.localtime(t["expires_at"])))
    except (OSError, ValueError):
        print("token: missing (run bambu_cloud.py login)")
    try:
        with open(_status_path()) as f:
            s = json.load(f)
        p = s.get("print") or {}
        print("status: connected=%s age=%.0fs state=%s layer=%s/%s error=%s"
              % (s.get("connected"), time.time() - s.get("at", 0), p.get("gcode_state"), p.get("layer_num"),
                 p.get("total_layer_num"), s.get("error")))
    except (OSError, ValueError):
        print("status: no file yet")


if __name__ == "__main__":
    {"login": login, "watch": watch, "check": check}.get((sys.argv[1:] or ["check"])[0], check)()
