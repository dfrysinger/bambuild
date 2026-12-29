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
import getpass, json, os, socket, ssl, struct, sys, threading, time, urllib.error, urllib.request, uuid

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


def load_token():
    return status_store.load_token(_token_path())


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
