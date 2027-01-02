#!/usr/bin/python3
"""Bambu Cloud client: CLI watcher, multi-device Cloud MQTT hub, and shared MQTT command builders.

  bambu_cloud.py login     interactive, run by the owner: email, password, emailed code -> token file (0600)
  bambu_cloud.py watch     service: subscribe to the printer's report on Bambu's cloud MQTT, merge the deltas,
                           write STATUS_FILE; asks for a full report ("pushall") on connect and every 5 min
  bambu_cloud.py check     prints whether a token exists, its expiry, and the status file's age (no secrets)

Zero-dependency stdlib MQTT 3.1.1 client (QoS 0) over TLS. Also provides `BambuCloudMqttHub`
and `BambuMqttCommandsMixin` (shared by LAN and Cloud clients) with thermal bounds enforcement
and credential redaction. Never logs tokens, access codes, user IDs, or printer serials.
"""
import copy, getpass, ipaddress, json, math, os, socket, ssl, struct, sys, threading, time, urllib.error, urllib.parse, urllib.request, uuid

try:
    from . import status_store
except ImportError:
    _HERE = os.path.dirname(os.path.abspath(__file__))
    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)
    import status_store  # noqa: E402


def _printer_specs():
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from bambu_core import printer_specs
    return printer_specs

def _atomic_replace(src, dst):
    try:
        from bambu_core import platform_paths
        platform_paths.atomic_replace(src, dst)
        return
    except ImportError:
        pass
    for attempt in range(9):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            is_retryable = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32)
            if not is_retryable or attempt >= 8:
                raise
            time.sleep(min(0.25, 0.025 * (attempt + 1)))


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
_DEFAULT_API = "https://api.bambulab.com"
_DEFAULT_MQTT_HOST = "us.mqtt.bambulab.com"
_DEFAULT_MQTT_PORT = 8883
API = (os.environ.get("BAM_CLOUD_API_URL") or _DEFAULT_API).rstrip("/")
MQTT_HOST = (os.environ.get("BAM_CLOUD_MQTT_HOST") or _DEFAULT_MQTT_HOST).strip()
MQTT_PORT = int(os.environ.get("BAM_CLOUD_MQTT_PORT") or _DEFAULT_MQTT_PORT)
UA = "bambu-printer-status/1.0 (read-only monitor)"


def _api_base():
    if API != _DEFAULT_API:
        return API.rstrip("/")
    return (os.environ.get("BAM_CLOUD_API_URL") or API).rstrip("/")


def _mqtt_host():
    if MQTT_HOST != _DEFAULT_MQTT_HOST:
        return MQTT_HOST.strip()
    return (os.environ.get("BAM_CLOUD_MQTT_HOST") or MQTT_HOST).strip()


def _mqtt_port():
    if MQTT_PORT != _DEFAULT_MQTT_PORT:
        return int(MQTT_PORT)
    raw = os.environ.get("BAM_CLOUD_MQTT_PORT")
    return int(raw) if raw else int(MQTT_PORT)
PUSHALL_EVERY_S = 300
PUSHALL_MIN_GAP_S = 2
KEEPALIVE_S = 60
URGENT_KEYS = ("gcode_state", "lights_report", "spd_lvl", "nozzle_target_temper", "bed_target_temper", "ams")


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


# ------------------------------------------------------------------ HTTP (login)
def api(method, path, body=None, token=None, base=None):
    base_url = (base or _api_base()).rstrip("/")
    h = {"Content-Type": "application/json", "User-Agent": UA}
    if token:
        h["Authorization"] = "Bearer " + token
    r = urllib.request.Request(base_url + path, data=json.dumps(body).encode() if body is not None else None,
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
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = _unique_tmp(path)
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(d, f)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        _atomic_replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise


def load_token(token_path=None):
    return status_store.load_token(token_path or _token_path())


def cloud_auth_status(token_path=None):
    """Return safe Bambu Cloud auth metadata (NEVER returns access/refresh tokens)."""
    try:
        tok_data = load_token(token_path)
    except (OSError, ValueError):
        return {"signed_in": False, "email": None, "has_token": False}
    if not isinstance(tok_data, dict):
        return {"signed_in": False, "email": None, "has_token": False}
    tok = str(tok_data.get("access_token") or "").strip()
    has_token = bool(tok)
    expires_at = tok_data.get("expires_at")
    expired = False
    if has_token and isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool):
        expired = time.time() >= float(expires_at)
    email = str(tok_data.get("email") or "").strip() or None
    return {
        "signed_in": bool(has_token and not expired),
        "email": email,
        "has_token": has_token,
    }


def _extract_tfa_cookie_token(hdr):
    """Extract `token=...` from HTTP Set-Cookie headers without logging or leaking secrets."""
    if not hdr:
        return None
    cookies = []
    get_all = getattr(hdr, "get_all", None)
    if callable(get_all):
        cookies = list(get_all("Set-Cookie") or ())
    if not cookies:
        raw = hdr.get("Set-Cookie") if hasattr(hdr, "get") else None
        if raw:
            cookies = [raw]
    for c_hdr in cookies:
        for part in str(c_hdr).replace(",", ";").split(";"):
            s = part.strip()
            if s.startswith("token="):
                val = s.split("=", 1)[1].strip()
                if val:
                    return val
    return None


def _safe_login_error(code, resp, default="Bambu Cloud login failed"):
    if isinstance(resp, dict):
        for key in ("error", "message", "msg"):
            val = resp.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:200]
        if resp.get("code") not in (None, "", 0, "0"):
            return "%s (code %s)" % (default, resp.get("code"))
    if code and int(code) >= 400:
        return "%s (HTTP %s)" % (default, code)
    return default


def _finalize_login_token(tok, resp_payload=None, email=None, commit_guard=None):
    """Fetch account profile & bound printers, persist token (0600), and return safe status."""
    r = resp_payload if isinstance(resp_payload, dict) else {}
    _, pref, _ = api("GET", "/v1/design-user-service/my/preference", token=tok)
    if not isinstance(pref, dict) or not pref.get("uid"):
        return {"ok": False, "error": "Signed in, but could not read the Bambu account profile"}
    _, bind, _ = api("GET", "/v1/iot-service/api/user/bind", token=tok)
    devs = (bind.get("devices") if isinstance(bind, dict) else None) or []
    dev = None
    if devs:
        dev = next((d for d in devs if d.get("online")), devs[0])
    try:
        expires_in = int(r.get("expiresIn") or 90 * 86400)
    except (TypeError, ValueError):
        expires_in = 90 * 86400
    expires = time.time() + max(60, expires_in)
    resolved_email = str(email or pref.get("email") or "").strip() or None
    token_doc = {
        "access_token": tok,
        "refresh_token": r.get("refreshToken"),
        "expires_at": expires,
        "uid": pref["uid"],
        "email": resolved_email,
        "dev_id": dev["dev_id"] if isinstance(dev, dict) and dev.get("dev_id") else None,
        "dev_name": dev.get("name") if isinstance(dev, dict) else None,
    }
    if commit_guard is not None:
        if not commit_guard(lambda: save_token(token_doc)):
            return {
                "ok": False,
                "signed_in": False,
                "aborted": True,
                "error": "Sign-in was superseded or signed out before completion",
            }
    else:
        save_token(token_doc)
    return {
        "ok": True,
        "signed_in": True,
        "email": resolved_email,
        "expires_at": expires,
        "device_count": len(devs),
        "dev_name": token_doc["dev_name"],
        "dev_product_name": dev.get("dev_product_name") if isinstance(dev, dict) else None,
    }


def start_login(email, password, commit_guard=None):
    """Begin non-interactive Bambu Cloud login; returns signed_in or needs_verification metadata.

    Never logs or returns passwords or cloud tokens.
    """
    acct = str(email or "").strip()
    pw = str(password or "")
    if not acct or not pw:
        return {"ok": False, "error": "Email and password are required"}
    try:
        code, r, _hdr = api(
            "POST",
            "/v1/user-service/user/login",
            {"account": acct, "password": pw, "apiError": ""},
        )
    except Exception as exc:
        return {"ok": False, "error": "Could not reach Bambu Cloud: %s" % str(exc)[:160]}
    finally:
        pw = None
        password = None

    r = r if isinstance(r, dict) else {}
    tok = r.get("accessToken")
    if tok:
        return _finalize_login_token(tok, r, email=acct, commit_guard=commit_guard)

    ltype = str(r.get("loginType") or "").strip()
    if ltype == "verifyCode":
        try:
            send_code, _send_data, _send_hdr = api(
                "POST",
                "/v1/user-service/user/sendemail/code",
                {"email": acct, "type": "codeLogin"},
            )
        except Exception as exc:
            return {"ok": False, "error": "Could not send verification email: %s" % str(exc)[:160]}
        if send_code < 200 or send_code >= 300:
            return {
                "ok": False,
                "signed_in": False,
                "error": "Bambu Cloud rejected verification email delivery (HTTP %d)" % send_code,
            }
        return {
            "ok": True,
            "signed_in": False,
            "needs_verification": True,
            "verification_type": "email_code",
            "tfa_key": None,
            "message": "Verification code sent to %s." % acct,
        }
    if ltype == "tfa":
        return {
            "ok": True,
            "signed_in": False,
            "needs_verification": True,
            "verification_type": "tfa",
            "tfa_key": r.get("tfaKey"),
            "message": "Enter the verification code from your authenticator app.",
        }
    return {"ok": False, "error": _safe_login_error(code, r)}


def complete_login_verification(
    email,
    code,
    tfa_key=None,
    verification_type="email_code",
    commit_guard=None,
):
    """Complete Bambu Cloud email-code or authenticator TFA verification and persist token (0600).

    Never logs or returns verification codes or cloud tokens.
    """
    acct = str(email or "").strip()
    vcode = str(code or "").strip()
    vtype = str(verification_type or "email_code").strip().lower()
    if not vcode:
        return {"ok": False, "error": "Verification code is required"}
    try:
        if vtype == "tfa":
            if not tfa_key:
                return {"ok": False, "error": "Missing 2FA session key — please sign in again"}
            http_code, r, hdr = api(
                "POST",
                "/api/sign-in/tfa",
                {"tfaKey": tfa_key, "tfaCode": vcode},
                base="https://bambulab.com",
            )
            r = r if isinstance(r, dict) else {}
            tok = _extract_tfa_cookie_token(hdr) or r.get("accessToken")
        else:
            if not acct:
                return {"ok": False, "error": "Email is required to verify code"}
            http_code, r, _hdr = api(
                "POST",
                "/v1/user-service/user/login",
                {"account": acct, "code": vcode},
            )
            r = r if isinstance(r, dict) else {}
            tok = r.get("accessToken")
    except Exception as exc:
        return {"ok": False, "error": "Verification request failed: %s" % str(exc)[:160]}
    finally:
        vcode = None
        code = None

    if not tok:
        return {"ok": False, "error": _safe_login_error(http_code, r, default="Verification failed")}
    return _finalize_login_token(tok, r, email=acct, commit_guard=commit_guard)


def logout(token_path=None):
    """Remove saved Bambu Cloud token file cleanly."""
    path = token_path or _token_path()
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    return {"ok": True, "signed_in": False}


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
        _api_base() + "/v1/iot-service/api/user/bind",
        headers={"Content-Type": "application/json", "User-Agent": UA, "Authorization": "Bearer " + token},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None, None
            payload = json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            e.close()
        except Exception:
            pass
        return None, None
    except Exception:
        return None, None
    raw_devs = payload.get("devices") if isinstance(payload, dict) else None
    if not isinstance(raw_devs, list):
        return None, None
    pspecs = _printer_specs()
    out = []
    for d in raw_devs:
        if not isinstance(d, dict):
            continue
        dev_id = str(d.get("dev_id") or "").strip()
        if not dev_id:
            continue
        prod = str(d.get("dev_product_name") or "").strip()
        mcode = str(d.get("dev_model_name") or "").strip()
        norm_model = pspecs.resolve_printer_model(prod, mcode)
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
    """Extract a printer's strict RFC1918 LAN IPv4 address from a Bambu MQTT `print` payload, or None."""
    if not isinstance(raw_print, dict):
        return None
    pspecs = _printer_specs()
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
                if isinstance(raw_ip, int):
                    if 0 < raw_ip <= 0xFFFFFFFF:
                        try:
                            cand = socket.inet_ntoa(struct.pack("<I", raw_ip))
                        except (OSError, struct.error):
                            cand = None
                elif isinstance(raw_ip, str) and raw_ip.strip():
                    s = raw_ip.strip()
                    if s.isdigit():
                        val = int(s)
                        if 0 < val <= 0xFFFFFFFF:
                            try:
                                cand = socket.inet_ntoa(struct.pack("<I", val))
                            except (OSError, struct.error):
                                cand = None
                    else:
                        cand = s
                if cand and pspecs.is_rfc1918_lan_ipv4(cand):
                    return str(ipaddress.IPv4Address(cand.strip()))
    ipcam = raw_print.get("ipcam")
    if isinstance(ipcam, dict):
        rtsp_url = str(ipcam.get("rtsp_url") or "").strip()
        if rtsp_url:
            try:
                host = urllib.parse.urlsplit(rtsp_url).hostname or ""
                if host and pspecs.is_rfc1918_lan_ipv4(host):
                    return str(ipaddress.IPv4Address(host.strip()))
            except ValueError:
                pass
    return None


def login():
    email = input("Bambu account email: ").strip()
    pw = getpass.getpass("Bambu password (not shown): ")
    res = start_login(email, pw)
    pw = None
    if not res.get("ok"):
        sys.exit("login failed: %s" % res.get("error", "unknown error"))
    if res.get("needs_verification"):
        vtype = res.get("verification_type") or "email_code"
        prompt = (
            "Code from your authenticator app: "
            if vtype == "tfa"
            else "Code from the email Bambu just sent: "
        )
        c = input(prompt).strip()
        res = complete_login_verification(
            email,
            c,
            tfa_key=res.get("tfa_key"),
            verification_type=vtype,
        )
        c = None
        if not res.get("ok"):
            sys.exit("login failed: %s" % res.get("error", "unknown error"))
    expires = res.get("expires_at") or (time.time() + 90 * 86400)
    print(
        "Signed in. Printer '%s' (%s). Token saved to %s, valid until %s."
        % (
            res.get("dev_name") or "none",
            res.get("dev_product_name") or "none",
            _token_path(),
            time.strftime("%Y-%m-%d", time.localtime(expires)),
        )
    )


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


def pkt_unsubscribe(pid, topic):
    body = struct.pack("!H", pid) + _str(topic)
    return bytes([0xA2]) + _len(len(body)) + body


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
            by = {str(x["id"]): x for x in b}
            for x in v:
                xk = str(x["id"])
                if xk in by:
                    merge(by[xk], x)
                else:
                    b.append(copy.deepcopy(x))
        else:
            base[k] = copy.deepcopy(v) if isinstance(v, (dict, list)) else v
    return base


def consume_pushall_trigger(now, last_push, trigger_file=None, min_gap=PUSHALL_MIN_GAP_S):
    """Return True and clear trigger_file when a client asked for an immediate full report."""
    path = trigger_file or _pushall_path()
    if now - last_push < min_gap or not os.path.exists(path):
        return False
    try:
        os.unlink(path)
        return True
    except OSError:
        return False


def write_status(state):
    path = _status_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = _unique_tmp(path)
    try:
        with open(tmp, "w") as f:
            json.dump(state, f)
        _atomic_replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise


_DEFAULT_BIND_REFRESH_S = 120.0


def _bind_refresh_interval_s():
    raw = str(os.environ.get("BAMBU_CLOUD_BIND_REFRESH_S") or "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return _DEFAULT_BIND_REFRESH_S


def _watch_bound_devices(tok_doc):
    """Resolve bound cloud serials and their `/user/bind` online status map.

    Returns `(primary, serials, online_by_serial, fetched_ok)`.
    """
    primary = str((tok_doc or {}).get("dev_id") or "").strip()
    serials = [primary] if primary else []
    online_by_serial = {}
    fetched_ok = False
    try:
        _uid, devs = fetch_bound_devices()
        fetched_ok = True
        for d in devs or []:
            if not isinstance(d, dict):
                continue
            did = str(d.get("dev_id") or "").strip()
            if not did:
                continue
            if did not in serials:
                serials.append(did)
            if "online" in d and d.get("online") is not None:
                online_by_serial[did] = bool(d.get("online"))
    except Exception:
        pass
    return primary, serials, online_by_serial, fetched_ok


def _watch_bound_serials(tok_doc):
    """Resolve all bound cloud serials to monitor (primary first, deduplicated, zero model favoritism)."""
    primary, serials, _online_map, _ok = _watch_bound_devices(tok_doc)
    return primary, serials


def _extract_topic_serial(topic):
    parts = str(topic or "").split("/")
    if len(parts) >= 3 and parts[0] == "device" and parts[1].strip() and parts[2] == "report":
        return parts[1].strip()
    return ""


def _disconnect_status_payload(state=None, dev=None, error="", now=None):
    """Build a disconnect/error status snapshot while preserving all known per-device entries."""
    ts = time.time() if now is None else float(now)
    devices = {}
    existing = status_store.read_status_json(_status_path())
    if isinstance(existing, dict) and isinstance(existing.get("devices"), dict):
        for sid, entry in existing["devices"].items():
            if not sid or not isinstance(entry, dict):
                continue
            d_copy = dict(entry)
            d_copy["connected"] = False
            d_copy["disconnected_at"] = ts
            devices[sid] = d_copy
    if isinstance(state, dict) and isinstance(state.get("devices"), dict):
        for sid, entry in state["devices"].items():
            if not sid or not isinstance(entry, dict):
                continue
            d_copy = dict(entry)
            if not d_copy.get("print") and sid in devices and isinstance(devices[sid].get("print"), dict):
                d_copy["print"] = dict(devices[sid]["print"])
                if "at" in devices[sid]:
                    d_copy["at"] = devices[sid]["at"]
            elif "at" not in d_copy and sid in devices and "at" in devices[sid]:
                d_copy["at"] = devices[sid]["at"]
            d_copy["connected"] = False
            d_copy["disconnected_at"] = ts
            devices[sid] = d_copy
    payload = {
        "connected": False,
        "error": error,
        "at": ts,
        "devices": devices,
    }
    if dev is not None:
        payload["device_id"] = dev
    elif isinstance(existing, dict) and existing.get("device_id") is not None:
        payload["device_id"] = existing.get("device_id")
    if isinstance(state, dict) and isinstance(state.get("print"), dict):
        payload["print"] = dict(state["print"])
    elif isinstance(existing, dict) and isinstance(existing.get("print"), dict):
        payload["print"] = dict(existing["print"])
    if isinstance(state, dict) and "token_expires_at" in state:
        payload["token_expires_at"] = state.get("token_expires_at")
    elif isinstance(existing, dict) and "token_expires_at" in existing:
        payload["token_expires_at"] = existing.get("token_expires_at")
    return payload


def watch(stop_event=None, max_runtime_s=None):
    """Single-writer multi-device Bambu Cloud MQTT watcher.

    Subscribes to every bound cloud serial on one MQTT socket, sends initial/periodic/trigger-driven
    `pushall` requests to every subscribed serial, refreshes `/user/bind` periodically to detect
    newly bound or offline printers, and persists per-serial snapshots under `state["devices"][dev_id]`
    while keeping the legacy top-level projection strictly pinned to the token's primary `dev_id`
    (never rotating top-level fields on secondary device traffic).
    """
    backoff = 5
    started_at = time.monotonic()
    bind_refresh_s = _bind_refresh_interval_s()
    while True:
        if stop_event is not None and stop_event.is_set():
            return
        if max_runtime_s is not None and (time.monotonic() - started_at) >= max_runtime_s:
            return
        try:
            t = load_token()
        except (OSError, ValueError):
            write_status(_disconnect_status_payload(None, None, "no token: run bambu_cloud.py login"))
            log("no token at %s; run: bambu_cloud.py login" % _token_path())
            if stop_event is not None or max_runtime_s is not None:
                return
            time.sleep(300)
            continue
        primary_dev, serials, online_by_serial, _ = _watch_bound_devices(t)
        bind_offline_serials = {sid for sid, is_on in online_by_serial.items() if is_on is False}
        dev = primary_dev or (serials[0] if serials else None)
        now_init = time.time()
        state = {
            "connected": False,
            "device_id": dev,
            "print": {"dev_id": dev, "gcode_state": "OFFLINE"} if (dev and online_by_serial.get(dev) is False) else {},
            "at": now_init,
            "token_expires_at": t.get("expires_at"),
            "devices": {
                sid: {
                    "connected": False,
                    "device_id": sid,
                    "print": {"dev_id": sid, "gcode_state": "OFFLINE"} if online_by_serial.get(sid) is False else {},
                    "at": now_init,
                    "token_expires_at": t.get("expires_at"),
                }
                for sid in serials
            },
        }
        sock = None
        try:
            mhost, mport = _mqtt_host(), _mqtt_port()
            raw = socket.create_connection((mhost, mport), timeout=30)
            try:
                sock = ssl.create_default_context().wrap_socket(raw, server_hostname=mhost)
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
                write_status(_disconnect_status_payload(state, dev, "broker refused: %s" % why))
                log("broker refused connection:", why)
                if stop_event is not None or max_runtime_s is not None:
                    return
                time.sleep(600 if rc in (4, 5) else backoff)
                continue
            pushall = json.dumps({"pushing": {"sequence_id": "0", "command": "pushall", "version": 1,
                                              "push_target": 1}}).encode()
            sub_pid = 0
            for sid in serials:
                sub_pid = (sub_pid % 60000) + 1
                sock.sendall(pkt_subscribe(sub_pid, "device/%s/report" % sid))
                sock.sendall(pkt_publish("device/%s/request" % sid, pushall))
            log("connected; subscribed to %d device(s); full reports requested" % len(serials))
            backoff = 5
            now_conn = time.time()
            has_offline = False
            for sid in serials:
                d_entry = state["devices"][sid]
                if online_by_serial.get(sid) is False:
                    d_entry["connected"] = False
                    d_entry["print"]["gcode_state"] = "OFFLINE"
                    d_entry["print"].setdefault("dev_id", sid)
                    d_entry["at"] = now_conn
                    has_offline = True
                else:
                    d_entry["connected"] = True
            if dev and online_by_serial.get(dev) is False:
                state["connected"] = False
                state["print"]["gcode_state"] = "OFFLINE"
                state["print"].setdefault("dev_id", dev)
                state["at"] = now_conn
                has_offline = True
            else:
                state["connected"] = True
            last_push = last_ping = last_bind_refresh = time.monotonic()
            ping_sent_at = None
            last_write = None
            dirty = has_offline
            sock.settimeout(0.5 if (stop_event is not None or max_runtime_s is not None) else 1.0)
            while True:
                if stop_event is not None and stop_event.is_set():
                    if dirty:
                        write_status(state)
                    return
                now_mono = time.monotonic()
                if max_runtime_s is not None and (now_mono - started_at) >= max_runtime_s:
                    if dirty:
                        write_status(state)
                    return
                if ping_sent_at is not None and (now_mono - ping_sent_at) >= PING_TIMEOUT_S:
                    raise ConnectionError("MQTT PINGRESP timeout")
                if (now_mono - last_bind_refresh) >= bind_refresh_s:
                    last_bind_refresh = now_mono
                    _, new_serials, new_online, fetched_ok = _watch_bound_devices(t)
                    if fetched_ok:
                        now_wall = time.time()
                        for sid in new_serials:
                            is_off = new_online.get(sid) is False
                            if is_off:
                                bind_offline_serials.add(sid)
                            elif new_online.get(sid) is True:
                                bind_offline_serials.discard(sid)
                            if sid not in serials:
                                serials.append(sid)
                                sub_pid = (sub_pid % 60000) + 1
                                sock.sendall(pkt_subscribe(sub_pid, "device/%s/report" % sid))
                                sock.sendall(pkt_publish("device/%s/request" % sid, pushall))
                            if sid not in state["devices"]:
                                state["devices"][sid] = {
                                    "connected": not is_off,
                                    "device_id": sid,
                                    "print": {"dev_id": sid, "gcode_state": "OFFLINE"} if is_off else {},
                                    "at": now_wall,
                                    "token_expires_at": t.get("expires_at"),
                                }
                                dirty = True
                            elif is_off:
                                d_entry = state["devices"][sid]
                                d_entry["connected"] = False
                                d_entry["print"]["gcode_state"] = "OFFLINE"
                                d_entry["print"].setdefault("dev_id", sid)
                                d_entry["at"] = now_wall
                                if sid == dev:
                                    state["connected"] = False
                                    state["print"]["gcode_state"] = "OFFLINE"
                                    state["print"].setdefault("dev_id", dev)
                                    state["at"] = now_wall
                                dirty = True
                            elif new_online.get(sid) is True and state["devices"][sid].get("connected") is False:
                                sock.sendall(pkt_publish("device/%s/request" % sid, pushall))
                        if dirty:
                            write_status(state)
                            last_write = now_mono
                            dirty = False
                if now_mono - last_push > PUSHALL_EVERY_S or consume_pushall_trigger(now_mono, last_push):
                    for sid in serials:
                        sock.sendall(pkt_publish("device/%s/request" % sid, pushall))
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
                topic, payload = parse_publish(flags, body)
                msg_dev = _extract_topic_serial(topic)
                if not msg_dev:
                    continue
                try:
                    msg = json.loads(payload)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if isinstance(msg.get("print"), dict):
                    p = msg["print"]
                    cmd = str(p.get("command") or "")
                    if cmd != "push_status" and str(p.get("result") or "").upper() == "FAILED":
                        continue
                    if msg_dev in bind_offline_serials:
                        # Do not let stale/queued IDLE MQTT reports overwrite a bind-derived OFFLINE
                        # state; only clear on /user/bind online=True or an explicit active print state.
                        incoming_state = str(p.get("gcode_state") or "").upper()
                        if incoming_state in ("RUNNING", "PREPARE", "PAUSE"):
                            bind_offline_serials.discard(msg_dev)
                        else:
                            continue
                    now_wall = time.time()
                    d_entry = state["devices"].setdefault(
                        msg_dev,
                        {
                            "connected": True,
                            "device_id": msg_dev,
                            "print": {},
                            "at": now_wall,
                            "token_expires_at": t.get("expires_at"),
                        },
                    )
                    merge(d_entry["print"], p)
                    if "dev_id" not in d_entry["print"]:
                        d_entry["print"]["dev_id"] = msg_dev
                    d_entry["at"] = now_wall
                    d_entry["connected"] = str(d_entry["print"].get("gcode_state") or "").upper() != "OFFLINE"
                    # Pin legacy top-level projection strictly to primary `dev` — never rotate on secondary reports.
                    if msg_dev == dev:
                        merge(state["print"], p)
                        if dev and "dev_id" not in state["print"]:
                            state["print"]["dev_id"] = dev
                        state["at"] = now_wall
                        state["connected"] = str(state["print"].get("gcode_state") or "").upper() != "OFFLINE"
                    dirty = True
                    now_write = time.monotonic()
                    if last_write is None or now_write - last_write >= 1.0 or any(k in p for k in URGENT_KEYS):
                        write_status(state)
                        last_write = now_write
                        dirty = False
        except (OSError, ConnectionError, ssl.SSLError) as e:
            safe_err = _printer_specs().redact_credentials(str(e), secret=t.get("access_token"))[:200]
            write_status(_disconnect_status_payload(state, dev, safe_err))
            log("connection lost:", safe_err, "; retrying in %ds" % backoff)
            if stop_event is not None or max_runtime_s is not None:
                return
            time.sleep(backoff)
            backoff = min(backoff * 2, 300)
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


def opt_float(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def opt_int(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def fan_raw_to_pct(val):
    """Convert Bambu firmware fan speed ('0'..'15' or 0..100) to 0.0..100.0%."""
    f = opt_float(val)
    if f is None:
        return None
    if f <= 15.0:
        return round(max(0.0, min(100.0, (f / 15.0) * 100.0)), 1)
    return round(max(0.0, min(100.0, f)), 1)


_opt_float = opt_float
_opt_int = opt_int
_fan_raw_to_pct = fan_raw_to_pct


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
    nozzle_left = None
    nozzle_left_target = None
    nozzle_right = None
    nozzle_right_target = None
    nozzle_rack = []
    active_nozzle = None
    dev_block = p.get("device") if isinstance(p.get("device"), dict) else {}
    dev_ext = (dev_block.get("extruder") or {}) if isinstance(dev_block, dict) else {}
    if isinstance(dev_ext, dict):
        active_nozzle = _opt_int(dev_ext.get("state"))
        ext_info = dev_ext.get("info") if isinstance(dev_ext.get("info"), list) else []
        for entry in ext_info:
            if not isinstance(entry, dict):
                continue
            if "snow" in entry:
                nozzle_rack.append(copy.deepcopy(entry))
            eid = _opt_int(entry.get("id"))
            if entry.get("temp") is not None:
                packed = _opt_int(entry.get("temp"))
                if packed is not None:
                    if eid == 0:
                        nozzle_left = float(packed & 0xFFFF)
                        nozzle_left_target = float((packed >> 16) & 0xFFFF)
                    elif nozzle_count >= 2 and eid == 1:
                        nozzle_right = float(packed & 0xFFFF)
                        nozzle_right_target = float((packed >> 16) & 0xFFFF)

    # Chamber sensor & heater target (P1/A1 lack a chamber thermistor and send a hardcoded 5°C placeholder)
    has_chamber_sensor = bool(caps.get("chamber_sensor", True))
    chamber_temp = _opt_float(p.get("chamber_temper")) if has_chamber_sensor else None
    chamber_target = None

    def _packed_ctc_int(raw_val):
        if isinstance(raw_val, int) and not isinstance(raw_val, bool) and raw_val > 0xFFFF:
            return raw_val
        if raw_val is not None and not isinstance(raw_val, bool):
            fv_ctc = _opt_float(raw_val)
            if fv_ctc is not None and fv_ctc > 65535:
                return int(fv_ctc)
        return None

    top_ctc = p.get("ctc") if isinstance(p.get("ctc"), dict) else None
    dev_ctc = dev_block.get("ctc") if isinstance(dev_block, dict) and isinstance(dev_block.get("ctc"), dict) else None
    dev_ctc_info = (dev_ctc.get("info") or {}) if isinstance(dev_ctc, dict) else {}
    top_ctc_info = (top_ctc.get("info") or {}) if isinstance(top_ctc, dict) else {}
    dev_ctc_raw_temp = dev_ctc_info.get("temp") if isinstance(dev_ctc_info, dict) else None
    dev_ctc_packed_iv = (
        dev_ctc_raw_temp
        if (isinstance(dev_ctc_raw_temp, int) and not isinstance(dev_ctc_raw_temp, bool) and dev_ctc_raw_temp >= 0)
        else _packed_ctc_int(dev_ctc_raw_temp)
    )
    if dev_ctc_packed_iv is not None and (has_chamber_heater or has_chamber_sensor):
        if has_chamber_sensor:
            chamber_temp = float(dev_ctc_packed_iv & 0xFFFF)
        if has_chamber_heater:
            chamber_target = float((dev_ctc_packed_iv >> 16) & 0xFFFF)
    else:
        if isinstance(top_ctc_info, dict) and top_ctc_info:
            ctc_info = top_ctc_info
        elif isinstance(dev_ctc_info, dict):
            ctc_info = dev_ctc_info
        else:
            ctc_info = {}
        if isinstance(ctc_info, dict) and (has_chamber_heater or has_chamber_sensor):
            raw_ctc_temp = ctc_info.get("temp")
            raw_ctc_tgt = ctc_info.get("target")
            packed_ctc_iv = _packed_ctc_int(raw_ctc_temp)
            if packed_ctc_iv is not None:
                if has_chamber_sensor:
                    chamber_temp = float(packed_ctc_iv & 0xFFFF)
                if has_chamber_heater:
                    chamber_target = float((packed_ctc_iv >> 16) & 0xFFFF)
            elif raw_ctc_tgt is not None:
                if has_chamber_heater:
                    chamber_target = _opt_float(raw_ctc_tgt)
                if has_chamber_sensor and chamber_temp is None and raw_ctc_temp is not None:
                    chamber_temp = _opt_float(raw_ctc_temp)
            elif raw_ctc_temp is not None:
                if isinstance(raw_ctc_temp, int) and not isinstance(raw_ctc_temp, bool):
                    if has_chamber_sensor and chamber_temp is None:
                        chamber_temp = float(raw_ctc_temp & 0xFFFF)
                    if has_chamber_heater:
                        chamber_target = float((raw_ctc_temp >> 16) & 0xFFFF)
                else:
                    fv = _opt_float(raw_ctc_temp)
                    if has_chamber_sensor and chamber_temp is None:
                        chamber_temp = fv

    ams_status_raw = _opt_int(p.get("ams_status"))
    ams_status_main = ((ams_status_raw >> 8) & 0xFF) if ams_status_raw is not None else 0
    gstate = str(p.get("gcode_state") or "IDLE").upper() if connected else "OFFLINE"

    # Camera availability: respect live ipcam.support_liveview_cams / cam_present when reported
    cameras = list(caps.get("cameras") or ["liveview"])
    ipcam = p.get("ipcam") if isinstance(p.get("ipcam"), dict) else {}
    live_cams = ipcam.get("support_liveview_cams")
    if isinstance(live_cams, int) and not isinstance(live_cams, bool) and live_cams > 0:
        _bit_cam_map = ((1, "liveview"), (2, "nozzle"), (4, "birdseye"))
        mapped = [cname for bit, cname in _bit_cam_map if (live_cams & bit) and cname in cameras]
        cameras = mapped or ["liveview"]
    else:
        if not isinstance(live_cams, list) or not live_cams:
            live_cams = ipcam.get("cam_present")
        if isinstance(live_cams, list) and len(live_cams) > 0:
            uniq_ids = []
            for cid in live_cams:
                iv = _opt_int(cid)
                if iv is not None and iv not in uniq_ids:
                    uniq_ids.append(iv)
            _explicit_cam_map = {1: "liveview", 2: "nozzle", 3: "birdseye"}
            if uniq_ids and all(iv in _explicit_cam_map for iv in uniq_ids):
                mapped = []
                for iv in uniq_ids:
                    cname = _explicit_cam_map[iv]
                    if cname in cameras and cname not in mapped:
                        mapped.append(cname)
                cameras = mapped or ["liveview"]
            elif len(uniq_ids) == 1:
                cameras = ["liveview"]
            elif len(uniq_ids) > 1 and len(cameras) > len(uniq_ids):
                cameras = cameras[:len(uniq_ids)]

    nozzle_temp = _opt_float(p.get("nozzle_temper"))
    if nozzle_temp is None:
        nozzle_temp = nozzle_left
    nozzle_target = _opt_float(p.get("nozzle_target_temper"))
    if nozzle_target is None:
        nozzle_target = nozzle_left_target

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
        "lan_ip": extract_lan_ip_from_print(p),
        "bed_mm": list(caps.get("bed_mm") or [256.0, 256.0]),
        "cameras": cameras,
        "temperatures": {
            "bed": _opt_float(p.get("bed_temper")),
            "bed_target": _opt_float(p.get("bed_target_temper")),
            "nozzle": nozzle_temp,
            "nozzle_target": nozzle_target,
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


class CloudPrinterError(RuntimeError):
    """Raised when a Bambu Cloud MQTT command fails or is rejected by the printer."""


class BambuMqttCommandsMixin:
    """Single-source-of-truth Bambu MQTT command builders shared by LAN and Cloud clients.

    Subclasses provide `_next_seq()` and `_publish(payload, wait_status_s=1.5, expect_cmd=None, expect_seq=None)`.
    """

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

    def _validate_mqtt_temp(self, target_c, kind, default_max):
        if isinstance(target_c, bool) or target_c is None:
            raise ValueError("%s target temperature must be numeric" % kind)
        try:
            val = float(target_c)
        except (TypeError, ValueError):
            raise ValueError("invalid %s target temperature: %r" % (kind, target_c))
        if not math.isfinite(val):
            raise ValueError("%s target temperature must be finite" % kind)
        max_c = int(default_max)
        model = getattr(self, "model", None)
        if model:
            caps = _printer_specs().printer_capabilities_for_model(model)
            if kind == "nozzle":
                max_c = int(caps.get("max_nozzle_temp_c") or default_max)
            elif kind == "bed":
                max_c = int(caps.get("max_bed_temp_c") or default_max)
            elif kind == "chamber":
                ch_max = int(caps.get("chamber_temp_max_c") or 0)
                if ch_max > 0:
                    max_c = ch_max
        t = int(round(val))
        if val < 0 or t < 0 or t > max_c:
            raise ValueError(
                "%s target temperature %r out of safe range 0..%dC" % (kind, target_c, max_c)
            )
        return t

    def set_nozzle_temp(self, target_c, nozzle=None):
        t = self._validate_mqtt_temp(target_c, "nozzle", 350)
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
        t = self._validate_mqtt_temp(target_c, "bed", 120)
        seq = self._next_seq()
        self._publish({"print": {"sequence_id": seq, "command": "gcode_line", "param": "M140 S%d\n" % t}})
        return {"ok": True, "target": t}

    def set_chamber_temp(self, target_c):
        t = self._validate_mqtt_temp(target_c, "chamber", 65)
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
        from bambu_core import printer_specs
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
        from bambu_core import printer_specs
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


class BambuCloudPrinterClient(BambuMqttCommandsMixin):
    """Per-printer command/status facade backed by the shared `BambuCloudMqttHub`."""

    def __init__(self, hub, serial, model="P1S"):
        self.hub = hub
        self.serial = str(serial or "").strip()
        self.model = str(model or "P1S")

    def _next_seq(self):
        return self.hub.next_seq()

    def get_status(self, wait_initial_s=2.5):
        return self.hub.get_status(self.serial, model=self.model, wait_initial_s=wait_initial_s)

    def _publish(self, payload, wait_status_s=1.5, expect_cmd=None, expect_seq=None, wait_cmd_s=5.0):
        return self.hub.publish_command(
            self.serial,
            payload,
            wait_status_s=wait_status_s,
            expect_cmd=expect_cmd,
            expect_seq=expect_seq,
            wait_cmd_s=wait_cmd_s,
        )


class BambuCloudMqttHub:
    """Single TLS MQTT connection to Bambu Cloud tracking all bound printers on the account.

    Subscribes to `device/<serial>/report` for every configured serial, deep-merges
    telemetry deltas per device, extracts each printer's local LAN IP from `net.info`,
    and normalizes status through `normalize_push_status` (SSOT).
    """

    def __init__(self, token_path=None):
        self.token_path = token_path
        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._wake_cv = threading.Condition(self._lock)
        self._wake_gen = 0
        self._wake_pending = False
        self._devices = {}         # serial -> {"model": str, "online_hint": bool}
        self._subscribed = set()   # serials subscribed on active socket
        self._pending_pushall = set()  # serials needing immediate pushall on connected socket
        self._raw_prints = {}      # serial -> merged print dict
        self._updated_at = {}      # serial -> unix ts
        self._status_seq = {}      # serial -> monotonic int per-device status counter
        self._status_cv = threading.Condition(self._lock)
        self._lan_ips = {}         # serial -> private IPv4 str
        self._device_ready = {}    # serial -> threading.Event
        self._waiters = {}         # (serial, cmd, seq) -> list of [Event, ack_dict]
        self._cmd_seq = 1
        self._sock = None
        self._connected = False
        self._last_error = None
        self._pid_seq = 10
        self._thread = None

    def next_seq(self):
        with self._lock:
            self._cmd_seq += 1
            return str(self._cmd_seq)

    def client_for(self, serial, model="P1S"):
        return BambuCloudPrinterClient(self, serial, model=model)

    def wake(self):
        """Wake the MQTT worker thread immediately (e.g., after login, sync, or device change)."""
        self._wake.set()
        with self._lock:
            self._wake_pending = True
            self._wake_gen += 1
            self._wake_cv.notify_all()

    def _wait_stop_or_wake(self, timeout_s):
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        with self._lock:
            if self._wake_pending:
                self._wake_pending = False
                self._wake.clear()
                return
            while not self._stop.is_set() and not self._wake_pending:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._wake_cv.wait(timeout=rem)
            self._wake_pending = False
            self._wake.clear()

    def _fail_fast_waiters_locked(self):
        for ev in self._device_ready.values():
            ev.set()
        for wlist in list(self._waiters.values()):
            for waiter in wlist:
                waiter[0].set()
        self._status_cv.notify_all()

    def set_devices(self, devices):
        """Update tracked cloud devices (`{serial: model}` or `{serial: {model, online}}`).

        Never performs blocking network I/O on the caller's thread; signals the MQTT
        worker thread to subscribe new serials and unsubscribe removed ones.
        """
        with self._lock:
            prev_devices = dict(self._devices)
            prev_serials = set(prev_devices.keys())
            norm = {}
            reonline_serials = []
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
                prev_meta = prev_devices.get(s)
                if prev_meta is not None:
                    was_online = bool(prev_meta.get("online_hint", True))
                    if was_online and not online_hint:
                        # Cloud /user/bind transitioned printer offline -> drop stale cached telemetry immediately
                        self._raw_prints.pop(s, None)
                        self._updated_at.pop(s, None)
                        self._pending_pushall.discard(s)
                        self._device_ready[s].clear()
                    elif not was_online and online_hint:
                        self._pending_pushall.add(s)
                        reonline_serials.append(s)
            serials_changed = set(norm.keys()) != prev_serials
            removed = [s for s in self._devices if s not in norm]
            for s in removed:
                self._raw_prints.pop(s, None)
                self._updated_at.pop(s, None)
                self._status_seq.pop(s, None)
                self._lan_ips.pop(s, None)
                self._pending_pushall.discard(s)
                ev = self._device_ready.pop(s, None)
                if ev is not None:
                    ev.set()
            self._devices = norm
            has_devices = bool(self._devices)
            should_wake = serials_changed or (bool(reonline_serials) and self._connected)
            self._status_cv.notify_all()
        if has_devices:
            self.start()
        if should_wake:
            self.wake()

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
        self.wake()
        with self._lock:
            sock = self._sock
            self._sock = None
            self._connected = False
            self._subscribed.clear()
            self._fail_fast_waiters_locked()
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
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
        with self._send_lock:
            for serial in serials:
                sock.sendall(pkt_subscribe(self._next_pid(), "device/%s/report" % serial))
                sock.sendall(pkt_publish("device/%s/request" % serial, pushall))
                with self._lock:
                    self._subscribed.add(serial)

    def _unsubscribe(self, sock, serials):
        with self._send_lock:
            for serial in serials:
                sock.sendall(pkt_unsubscribe(self._next_pid(), "device/%s/report" % serial))
                with self._lock:
                    self._subscribed.discard(serial)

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
        now_ts = time.time()
        with self._lock:
            if serial not in self._devices:
                return
            for section_key in ("print", "system", "info"):
                sec = msg.get(section_key)
                if not isinstance(sec, dict):
                    continue
                cmd = str(sec.get("command") or "")
                seq = str(sec.get("sequence_id") or "")
                if cmd and cmd != "push_status":
                    exact_key = (serial, cmd, seq)
                    wild_key = (serial, cmd, "*")
                    delivered = False
                    if exact_key in self._waiters:
                        for w in list(self._waiters[exact_key]):
                            w[1] = copy.deepcopy(sec)
                            w[0].set()
                            delivered = True
                    if not delivered and wild_key in self._waiters and self._waiters[wild_key]:
                        w = self._waiters[wild_key][0]
                        w[1] = copy.deepcopy(sec)
                        w[0].set()
                        delivered = True
                    if delivered:
                        self._status_cv.notify_all()
            p = msg.get("print")
            if isinstance(p, dict):
                cmd = str(p.get("command") or "")
                if cmd in ("push_status", "") or "gcode_state" in p or "ams" in p or "bed_temper" in p:
                    if cmd == "push_status" or p.get("result") != "FAILED":
                        cur = self._raw_prints.setdefault(serial, {})
                        merge(cur, p)
                        self._updated_at[serial] = now_ts
                        self._status_seq[serial] = self._status_seq.get(serial, 0) + 1
                        lan_ip = extract_lan_ip_from_print(cur)
                        if lan_ip:
                            self._lan_ips[serial] = lan_ip
                        ev = self._device_ready.get(serial)
                        if ev is not None:
                            ev.set()
                        self._status_cv.notify_all()

    def _remove_waiter_locked(self, waiter_key, waiter):
        wlist = self._waiters.get(waiter_key)
        if not wlist:
            return
        try:
            wlist.remove(waiter)
        except ValueError:
            pass
        if not wlist:
            self._waiters.pop(waiter_key, None)

    def publish_command(self, serial, payload, wait_status_s=1.5, expect_cmd=None, expect_seq=None, wait_cmd_s=5.0):
        """Publish a Bambu MQTT request to `device/<serial>/request` over the shared Cloud MQTT connection."""
        s = str(serial or "").strip()
        if not s:
            raise CloudPrinterError("missing printer serial for Cloud MQTT command")
        self.start()
        # Infer command & sequence_id so we catch explicit firmware FAILED acks automatically,
        # injecting a unique sequence_id if omitted so concurrent commands never collide.
        send_payload = payload
        inferred_cmd = expect_cmd
        inferred_seq = expect_seq
        if isinstance(payload, dict):
            for sec_key in ("print", "system", "info"):
                sec = payload.get(sec_key)
                if isinstance(sec, dict) and sec.get("command"):
                    if not sec.get("sequence_id"):
                        new_seq = str(expect_seq) if expect_seq else self.next_seq()
                        send_payload = dict(payload)
                        sec_copy = dict(sec)
                        sec_copy["sequence_id"] = new_seq
                        send_payload[sec_key] = sec_copy
                        sec = sec_copy
                    if not inferred_cmd:
                        inferred_cmd = str(sec.get("command"))
                    if not inferred_seq:
                        inferred_seq = str(sec.get("sequence_id") or "*")
                    break

        with self._lock:
            ev = self._device_ready.get(s)
        if ev is not None and not ev.is_set():
            ev.wait(timeout=3.0)

        waiter_key = None
        waiter = None
        with self._lock:
            sock = self._sock
            if not self._connected or sock is None:
                raise CloudPrinterError(
                    "Bambu Cloud MQTT is not connected (%s)" % (self._last_error or "offline")
                )
            prev_seq = self._status_seq.get(s, 0)
            if inferred_cmd:
                waiter_key = (s, str(inferred_cmd), str(inferred_seq or "*"))
                waiter = [threading.Event(), None]
                self._waiters.setdefault(waiter_key, []).append(waiter)

        topic = "device/%s/request" % s
        raw = json.dumps(send_payload).encode("utf-8")
        try:
            with self._send_lock:
                sock.sendall(pkt_publish(topic, raw))
        except OSError as e:
            if waiter_key is not None and waiter is not None:
                with self._lock:
                    self._remove_waiter_locked(waiter_key, waiter)
            safe_err = _printer_specs().redact_credentials(str(e))[:160]
            raise CloudPrinterError("Bambu Cloud MQTT publish failed: %s" % safe_err)

        ack = None
        if expect_cmd and waiter is not None:
            waiter[0].wait(timeout=wait_cmd_s)
            with self._lock:
                self._remove_waiter_locked(waiter_key, waiter)
            ack = waiter[1]
            if isinstance(ack, dict) and str(ack.get("result") or "").upper() == "FAILED":
                reason = ack.get("reason") or ("err_code=%s" % ack.get("err_code"))
                raise CloudPrinterError("Printer rejected command %r: %s" % (inferred_cmd, reason))
            if ack is None:
                raise CloudPrinterError("Timed out waiting for ack for %r" % expect_cmd)
            return ack

        if wait_status_s > 0:
            deadline = time.monotonic() + wait_status_s
            with self._status_cv:
                while (
                    self._connected
                    and self._status_seq.get(s, 0) == prev_seq
                    and (waiter is None or not waiter[0].is_set())
                ):
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    self._status_cv.wait(timeout=rem)
                # If a streaming push_status arrived before an explicit command ack, give a
                # brief bounded grace window so a matching FAILED rejection is not dropped.
                if self._connected and waiter is not None and not waiter[0].is_set():
                    ack_grace_deadline = min(deadline, time.monotonic() + 0.25)
                    while self._connected and not waiter[0].is_set():
                        rem = ack_grace_deadline - time.monotonic()
                        if rem <= 0:
                            break
                        self._status_cv.wait(timeout=rem)
        if waiter is not None:
            with self._lock:
                self._remove_waiter_locked(waiter_key, waiter)
            ack = waiter[1]
            if isinstance(ack, dict) and str(ack.get("result") or "").upper() == "FAILED":
                reason = ack.get("reason") or ("err_code=%s" % ack.get("err_code"))
                raise CloudPrinterError("Printer rejected command %r: %s" % (inferred_cmd, reason))
        return ack

    def _run_loop(self):
        backoff = 2.0
        pushall = json.dumps({
            "pushing": {"sequence_id": "0", "command": "pushall", "version": 1, "push_target": 1}
        }).encode("utf-8")
        while not self._stop.is_set():
            with self._lock:
                serials = list(self._devices.keys())
                if serials:
                    self._wake_pending = False
            if not serials:
                self._wait_stop_or_wake(2.0)
                continue
            try:
                tok = load_token(self.token_path)
            except (OSError, ValueError):
                with self._lock:
                    self._connected = False
                    self._last_error = "no Bambu Cloud token"
                    self._fail_fast_waiters_locked()
                self._wait_stop_or_wake(15.0)
                continue
            uid = str((tok or {}).get("uid") or "").strip()
            access_token = str((tok or {}).get("access_token") or "").strip()
            if not uid or not access_token:
                with self._lock:
                    self._connected = False
                    self._last_error = "incomplete Bambu Cloud token"
                    self._fail_fast_waiters_locked()
                self._wait_stop_or_wake(15.0)
                continue

            sock = None
            try:
                mhost, mport = _mqtt_host(), _mqtt_port()
                raw = socket.create_connection((mhost, mport), timeout=15.0)
                try:
                    sock = ssl.create_default_context().wrap_socket(raw, server_hostname=mhost)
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
                        self._fail_fast_waiters_locked()
                    try:
                        sock.close()
                    except OSError:
                        pass
                    sock = None
                    self._wait_stop_or_wake(60.0 if rc in (4, 5) else backoff)
                    backoff = min(backoff * 2.0, 60.0)
                    continue

                with self._lock:
                    if self._stop.is_set():
                        break
                    self._sock = sock
                    self._connected = True
                    self._last_error = None
                    self._subscribed.clear()
                    self._raw_prints.clear()
                    self._updated_at.clear()
                    self._status_seq.clear()
                    for ev in self._device_ready.values():
                        ev.clear()
                    init_serials = list(self._devices.keys())

                self._subscribe_and_pushall(sock, init_serials)
                backoff = 2.0
                last_push = last_ping = time.monotonic()
                ping_sent_at = None
                sock.settimeout(0.5)

                while not self._stop.is_set():
                    with self._lock:
                        cur_devices = set(self._devices.keys())
                        to_sub = [s for s in self._devices if s not in self._subscribed]
                        to_unsub = [s for s in self._subscribed if s not in cur_devices]
                        to_pushall = [s for s in list(self._pending_pushall) if s in self._subscribed and s in cur_devices]
                        for s in to_pushall:
                            self._pending_pushall.discard(s)
                    if not cur_devices:
                        with self._lock:
                            self._connected = False
                            self._sock = None
                            self._subscribed.clear()
                            self._fail_fast_waiters_locked()
                        try:
                            sock.close()
                        except OSError:
                            pass
                        sock = None
                        break
                    if to_unsub:
                        self._unsubscribe(sock, to_unsub)
                    if to_sub:
                        self._subscribe_and_pushall(sock, to_sub)
                    if to_pushall:
                        with self._send_lock:
                            for s in to_pushall:
                                sock.sendall(pkt_publish("device/%s/request" % s, pushall))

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
                safe_err = _printer_specs().redact_credentials(str(e), secret=access_token)[:200]
                with self._lock:
                    self._connected = False
                    self._sock = None
                    self._subscribed.clear()
                    self._last_error = safe_err
                    self._fail_fast_waiters_locked()
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                    sock = None
                if not self._stop.is_set():
                    self._wait_stop_or_wake(backoff)
                    backoff = min(backoff * 2.0, 60.0)
            finally:
                with self._lock:
                    if self._sock is sock:
                        self._sock = None
                    if self._stop.is_set():
                        self._connected = False
                        self._subscribed.clear()
                        self._fail_fast_waiters_locked()
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                    sock = None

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
            cached_lan_ip = self._lan_ips.get(s)
        now_ts = time.time()
        fresh = bool(upd is not None and (now_ts - upd) <= float(max_age_s))
        gstate_raw = str(raw.get("gcode_state") or "").strip().upper()
        has_state = bool(gstate_raw and gstate_raw != "OFFLINE")
        is_connected = bool(conn and fresh and has_state)
        out = normalize_push_status(
            raw, model=eff_model, serial=s, connected=is_connected, updated_at=upd, now=now_ts,
        )
        if not out.get("lan_ip") and cached_lan_ip:
            out["lan_ip"] = cached_lan_ip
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
