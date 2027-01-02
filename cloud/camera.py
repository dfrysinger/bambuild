#!/usr/bin/env python3
"""Unified camera engine for BamBuild: Bambu LAN (:6000 TLS JPEG & :322 RTSPS),
gateway HTTP/MJPEG, and arbitrary external RTSP/HTTP webcams.

Works in cloud mode with "LAN Only Liveview" enabled on Bambu printers (access code
from the owner's cloud device list or per-printer config, kept in memory only and
redacted from all logs/errors), or with any external RTSP/RTSPS/HTTP MJPEG/JPEG URL.

    camera.py probe                             # test default LAN camera for 5 s
    camera.py snap OUT.jpg                      # save one frame
    camera.py --model H2D --cam nozzle snap a.jpg
    camera.py --url rtsp://... snap a.jpg       # external RTSP/HTTP webcam
    camera.py --printer-id p1s-default snap a.jpg
    camera.py watch                             # on-demand watcher (com.bambuild.camera)
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid

try:
    from . import bambu_cloud, status_store
except ImportError:
    _HERE = os.path.dirname(os.path.abspath(__file__))
    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)
    import bambu_cloud  # noqa: E402
    import status_store  # noqa: E402

try:
    from bambu_core import platform_paths as _platform_paths
except ImportError:
    _platform_paths = None


def _fallback_state_dir():
    env = str(os.environ.get("BAM_STATE_DIR") or "").strip()
    return os.path.abspath(os.path.expanduser(env)) if env else os.path.expanduser("~/.bambuild")


def _fallback_config_dir():
    env = str(os.environ.get("BAM_CONFIG_DIR") or "").strip()
    if env:
        return os.path.abspath(os.path.expanduser(env))
    if sys.platform.startswith("win"):
        appdata = str(os.environ.get("APPDATA") or "").strip()
        if appdata:
            return os.path.abspath(os.path.join(appdata, "BamBuild"))
        return os.path.expanduser("~/AppData/Roaming/BamBuild")
    xdg = str(os.environ.get("XDG_CONFIG_HOME") or "").strip()
    if xdg:
        return os.path.join(os.path.abspath(os.path.expanduser(xdg)), "bambuild")
    return os.path.expanduser("~/.config/bambuild")


def _fallback_camera_dir():
    env = str(os.environ.get("PRINTER_GATEWAY_CAMERA_DIR") or "").strip()
    if env:
        return os.path.abspath(os.path.expanduser(env))
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/printer-gateway/camera")
    if sys.platform.startswith("win"):
        local_app = str(os.environ.get("LOCALAPPDATA") or "").strip()
        if local_app:
            return os.path.abspath(os.path.join(local_app, "BamBuild", "gateway", "camera"))
    return os.path.join(_fallback_state_dir(), "gateway", "camera")


def _popen_hidden_kwargs():
    if _platform_paths is not None:
        return _platform_paths.popen_hidden_kwargs()
    return {"creationflags": 0x08000000} if sys.platform.startswith("win") else {}


CONF = os.path.join(
    _platform_paths.bambuild_config_dir() if _platform_paths is not None else _fallback_config_dir(),
    "printer",
)
_DEFAULT_PRINTERS_CONFIG = (
    _platform_paths.printers_config_path()
    if _platform_paths is not None
    else os.path.join(_fallback_state_dir(), "printers.json")
)
DEFAULT_PRINTERS_CONFIG = _DEFAULT_PRINTERS_CONFIG
_DEFAULT_TOKEN_FILE = status_store.token_file()
TOKEN_FILE = _DEFAULT_TOKEN_FILE


def _token_path():
    return TOKEN_FILE if TOKEN_FILE != _DEFAULT_TOKEN_FILE else status_store.token_file()


def _printers_config_path(config_path=None):
    if config_path:
        return os.path.expanduser(config_path)
    env_p = str(os.environ.get("BAM_PRINTERS_CONFIG") or "").strip()
    if env_p:
        return os.path.expanduser(env_p)
    if DEFAULT_PRINTERS_CONFIG != _DEFAULT_PRINTERS_CONFIG:
        return os.path.expanduser(DEFAULT_PRINTERS_CONFIG)
    if _platform_paths is not None:
        return _platform_paths.printers_config_path()
    env_state = str(os.environ.get("BAM_STATE_DIR") or "").strip()
    if env_state:
        return os.path.join(os.path.abspath(os.path.expanduser(env_state)), "printers.json")
    env_home = str(os.environ.get("BAMBUILD_HOME") or "").strip()
    if env_home:
        return os.path.join(os.path.abspath(os.path.expanduser(env_home)), "printers.json")
    return os.path.join(_fallback_state_dir(), "printers.json")


CAMERA_DIR = (
    _platform_paths.default_camera_dir()
    if _platform_paths is not None
    else _fallback_camera_dir()
)
PORT = 6000
RTSPS_PORT = 322
RTSPS_CAMERA_PATHS = {
    "liveview": "/streaming/live/1",
    "nozzle": "/streaming/live/2",
    "birdseye": "/streaming/live/3",
}
_ALLOWED_URL_SCHEMES = frozenset({"http", "https", "rtsp", "rtsps"})
LINGER_S = 60          # keep the camera this long after the last request
OFF_BACKOFF_S = 30     # printer off / unreachable
AUTH_BACKOFF_S = 300   # dropped right after auth: LAN live view off, or the code changed

_code = None
_codes_by_dev = {}


def _load_printer_specs():
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from bambu_core import printer_specs as _printer_specs
    return _printer_specs


def camera_protocol_for_model(model):
    """Return LAN camera streaming protocol for a Bambu printer model: 'tls_jpeg' (:6000) or 'rtsps' (:322)."""
    return _load_printer_specs().camera_protocol_for_model(model)


def validate_camera_url(url):
    """Validate an external camera URL (fail-closed to http/https/rtsp/rtsps with a host)."""
    raw = str(url or "").strip()
    if not raw:
        raise ValueError("camera URL is empty")
    parsed = urllib.parse.urlsplit(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in _ALLOWED_URL_SCHEMES:
        raise ValueError("unsupported camera URL scheme %r (allowed: http, https, rtsp, rtsps)" % scheme)
    if not (parsed.hostname or "").strip():
        raise ValueError("camera URL missing hostname")
    return raw


def build_rtsps_url(ip, code, port=RTSPS_PORT, cam="liveview", user="bblp"):
    """Build RTSPS :322 LAN live-view URL (for P2S/P3C/X1/X2D/H-series). Never log unredacted."""
    cam_key = str(cam or "liveview").strip().lower()
    path = RTSPS_CAMERA_PATHS.get(cam_key, RTSPS_CAMERA_PATHS["liveview"])
    enc_user = urllib.parse.quote(str(user or "bblp"), safe="")
    enc_code = urllib.parse.quote(str(code or ""), safe="")
    return "rtsps://%s:%s@%s:%d%s" % (enc_user, enc_code, str(ip).strip(), int(port), path)


def redact_credentials(text, secret=None):
    """Redact any embedded RTSP(S)/HTTP(S) password and any raw/URL-encoded access code from strings."""
    return _load_printer_specs().redact_credentials(text, secret=secret)


def _iter_mjpeg_frames(stream, chunk_size=65536, max_frame_bytes=5_000_000):
    """Extract concatenated JPEG frames (SOI 0xFFD8 .. EOI 0xFFD9) from a binary stream."""
    buf = bytearray()
    while True:
        chunk = stream.read(chunk_size)
        if not chunk:
            break
        buf.extend(chunk)
        while True:
            soi = buf.find(b"\xff\xd8")
            if soi < 0:
                del buf[:]
                break
            if soi > 0:
                del buf[:soi]
            eoi = buf.find(b"\xff\xd9", 2)
            if eoi < 0:
                if len(buf) > max_frame_bytes:
                    del buf[:]
                break
            jpg = bytes(buf[:eoi + 2])
            del buf[:eoi + 2]
            if len(jpg) <= max_frame_bytes:
                yield jpg


def rtsp_url_frames(url, timeout=15, ffmpeg_bin=None, secret=None, verify_tls=True, on_proc=None):
    """Yield JPEG frames from any RTSP/RTSPS URL via ffmpeg (`-rtsp_transport tcp`)."""
    clean_url = validate_camera_url(url)
    scheme = urllib.parse.urlsplit(clean_url).scheme.lower()
    if scheme not in ("rtsp", "rtsps"):
        raise ValueError("rtsp_url_frames requires rtsp:// or rtsps:// URL")
    ffmpeg = ffmpeg_bin or (_platform_paths.find_ffmpeg() if _platform_paths is not None else shutil.which("ffmpeg"))
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found in PATH; install ffmpeg for RTSP/RTSPS camera streaming")
    cmd = [
        ffmpeg,
        "-hide_banner", "-loglevel", "error",
        "-fflags", "nobuffer",
        "-flags", "low_delay",
        "-probesize", "1000000",
        "-analyzeduration", "2000000",
        "-rtsp_transport", "tcp",
        "-timeout", str(int(max(1, float(timeout)) * 1_000_000)),
    ]
    if scheme == "rtsps" and not verify_tls:
        cmd.extend(["-tls_verify", "0"])
    cmd.extend([
        "-i", clean_url,
        "-f", "image2pipe",
        "-vcodec", "mjpeg",
        "-q:v", "5",
        "pipe:1",
    ])
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **_popen_hidden_kwargs(),
    )
    if on_proc is not None:
        on_proc(proc)
    err_tail = bytearray()
    max_err_bytes = 4096

    def _drain_stderr(pipe):
        if pipe is None:
            return
        try:
            while True:
                chunk = pipe.read(4096)
                if not chunk:
                    break
                if len(chunk) >= max_err_bytes:
                    err_tail[:] = chunk[-max_err_bytes:]
                else:
                    err_tail.extend(chunk)
                    if len(err_tail) > max_err_bytes:
                        del err_tail[:-max_err_bytes]
        except (OSError, ValueError):
            pass

    drain_t = threading.Thread(
        target=_drain_stderr, args=(proc.stderr,), name="ffmpeg-stderr-drain", daemon=True,
    )
    drain_t.start()
    yielded = 0
    try:
        for jpg in _iter_mjpeg_frames(proc.stdout):
            yielded += 1
            yield jpg
        rc = proc.wait(timeout=5)
        drain_t.join(timeout=2.0)
        err_raw = bytes(err_tail).decode("utf-8", "replace").strip()
        err_safe = redact_credentials(err_raw, secret=secret)
        if rc != 0 or yielded == 0:
            if re.search(r"401|unauthorized|authentication|forbidden", err_safe, re.I):
                raise AuthDropped("RTSP(S) authentication failed: %s" % (err_safe or "exit %d" % rc))
            raise ConnectionError("RTSP(S) stream ended (%s)" % (err_safe or "exit %d" % rc))
    finally:
        if on_proc is not None:
            try:
                on_proc(None)
            except Exception:
                pass
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
        except OSError:
            pass
        drain_t.join(timeout=1.0)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass


def rtsps_frames(ip=None, code=None, cam="liveview", port=RTSPS_PORT, timeout=15,
                 refresh_code=False, dev_id=None, ffmpeg_bin=None, on_proc=None):
    """Yield JPEG frames over Bambu RTSPS :322 via ffmpeg, redacting credentials in all errors."""
    host = ip or printer_ip()
    secret = code if code is not None else access_code(refresh_code, dev_id=dev_id)
    url = build_rtsps_url(host, secret, port=port, cam=cam)
    # Bambu LAN printers serve :322 with a self-signed/private-CA cert (matching tls_jpeg_frames)
    yield from rtsp_url_frames(
        url, timeout=timeout, ffmpeg_bin=ffmpeg_bin, secret=secret, verify_tls=False, on_proc=on_proc,
    )


def http_snapshot(url, headers=None, timeout=5.0):
    """Fetch one JPEG snapshot from an HTTP/HTTPS URL -> (jpeg_bytes, timestamp_str|None)."""
    clean_url = validate_camera_url(url)
    scheme = urllib.parse.urlsplit(clean_url).scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("http_snapshot requires http:// or https:// URL")
    req = urllib.request.Request(clean_url, headers=dict(headers or {}), method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.getcode() != 200:
            return None, None
        ctype = (resp.headers.get("Content-Type") or "").lower()
        stamp = resp.headers.get("X-Bambuddy-Frame-Timestamp") or resp.headers.get("X-Camera-Timestamp")
        if "multipart/" in ctype:
            for jpg in _iter_mjpeg_frames(resp):
                return jpg, stamp
            return None, stamp
        jpg = resp.read(5_000_000)
        if jpg and jpg[:2] == b"\xff\xd8":
            return jpg, stamp
    return None, None


def http_mjpeg_frames(url, headers=None, timeout=15.0, poll_interval=0.5):
    """Yield JPEG frames from an HTTP/HTTPS MJPEG stream, or poll a single-frame JPEG snapshot endpoint."""
    clean_url = validate_camera_url(url)
    scheme = urllib.parse.urlsplit(clean_url).scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("http_mjpeg_frames requires http:// or https:// URL")
    req = urllib.request.Request(clean_url, headers=dict(headers or {}), method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        ctype = (resp.headers.get("Content-Type") or "").lower()
        if "multipart/" in ctype:
            yield from _iter_mjpeg_frames(resp)
            return
        first = resp.read(5_000_000)
        if first and first[:2] == b"\xff\xd8":
            yield first
    # Non-multipart snapshot endpoint: poll cleanly for subsequent frames
    interval = max(0.1, float(poll_interval))
    while True:
        time.sleep(interval)
        jpg, _ = http_snapshot(clean_url, headers=headers, timeout=min(timeout, 5.0))
        if jpg:
            yield jpg


def printer_ip():
    with open(CONF) as f:
        return f.read().splitlines()[1].strip()


def access_code(refresh=False, dev_id=None):
    """Look up a Bambu printer's LAN access code from the owner's cloud bind list (cached in memory)."""
    global _code
    if dev_id:
        key = str(dev_id).strip()
        if not refresh and key in _codes_by_dev:
            return _codes_by_dev[key]
        tok = status_store.load_token(_token_path())
        _, bind, _ = bambu_cloud.api("GET", "/v1/iot-service/api/user/bind", token=tok["access_token"])
        dev = next((d for d in bind.get("devices", []) if d.get("dev_id") == key), None)
        if not dev or not dev.get("dev_access_code"):
            raise RuntimeError("cloud device list has no access code for dev_id %r" % key)
        _codes_by_dev[key] = dev["dev_access_code"]
        return _codes_by_dev[key]
    if _code is None or refresh:
        tok = status_store.load_token(_token_path())
        _, bind, _ = bambu_cloud.api("GET", "/v1/iot-service/api/user/bind", token=tok["access_token"])
        dev = next(d for d in bind.get("devices", []) if d.get("dev_id") == tok["dev_id"])
        if not dev.get("dev_access_code"):
            raise RuntimeError("cloud device list has no access code")
        _code = dev["dev_access_code"]
    return _code


def auth_packet(code, user="bblp"):
    return (struct.pack("<IIII", 0x40, 0x3000, 0, 0)
            + user.encode().ljust(32, b"\0") + code.encode().ljust(32, b"\0"))


class AuthDropped(ConnectionError):
    pass


def _read(sock, n, first=False):
    b = bytearray()
    while len(b) < n:
        chunk = sock.recv(n - len(b))
        if not chunk:
            raise (AuthDropped if first else ConnectionError)("camera closed the connection")
        b += chunk
    return bytes(b)


def tls_jpeg_frames(ip=None, code=None, port=PORT, timeout=15, refresh_code=False, dev_id=None, on_sock=None):
    """Yield JPEG frames over Bambu P1/A1 TLS JPEG stream (:6000). Connects before asking the cloud
    for the access code so an unreachable printer costs no API call."""
    host = ip or printer_ip()
    raw = socket.create_connection((host, int(port)), timeout=timeout)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE          # the printer's certificate is self-signed
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        wrapped = ctx.wrap_socket(raw, server_hostname=host)
    except Exception:
        try:
            raw.close()
        except OSError:
            pass
        raise
    if on_sock is not None:
        on_sock(wrapped)
    try:
        with wrapped as s:
            secret = code if code is not None else access_code(refresh_code, dev_id=dev_id)
            s.sendall(auth_packet(secret))
            first = True
            while True:
                hdr = _read(s, 16, first)
                first = False
                size = struct.unpack("<I", hdr[:4])[0]
                if not 0 < size < 5_000_000:
                    raise ValueError("bad frame header (size %d)" % size)
                jpg = _read(s, size)
                if not (jpg[:2] == b"\xff\xd8" and jpg[-2:] == b"\xff\xd9"):
                    raise ValueError("frame is not a JPEG")
                yield jpg
    finally:
        if on_sock is not None:
            on_sock(None)


def frames(timeout=15, refresh_code=False):
    """Backwards-clean default TLS JPEG stream (:6000) using ~/.config/bambuild/printer."""
    yield from tls_jpeg_frames(timeout=timeout, refresh_code=refresh_code)


def stream_frames(model=None, cam="liveview", ip=None, code=None, port=None, dev_id=None,
                  timeout=15, refresh_code=False, ffmpeg_bin=None):
    """Dispatch Bambu LAN live-view frame stream based on model ('rtsps' :322 vs 'tls_jpeg' :6000)."""
    if model and camera_protocol_for_model(model) == "rtsps":
        return rtsps_frames(
            ip=ip, code=code, cam=cam, port=port or RTSPS_PORT,
            timeout=timeout, refresh_code=refresh_code, dev_id=dev_id, ffmpeg_bin=ffmpeg_bin,
        )
    return tls_jpeg_frames(
        ip=ip, code=code, port=port or PORT,
        timeout=timeout, refresh_code=refresh_code, dev_id=dev_id,
    )


def _headers_from_entry(entry):
    headers = dict(entry.get("headers") or {}) if isinstance(entry, dict) else {}
    token_env = entry.get("token_env") if isinstance(entry, dict) else None
    if token_env:
        tok = os.environ.get(str(token_env))
        if tok:
            headers.setdefault("Authorization", "Bearer %s" % tok)
    return headers


def _access_code_from_cfg(entry, printer=None):
    for src in (entry, printer):
        if not isinstance(src, dict):
            continue
        if src.get("access_code"):
            return str(src["access_code"])
        env_k = src.get("access_code_env")
        if env_k and os.environ.get(str(env_k)):
            return os.environ[str(env_k)]
    return None


def _source_from_url(url, explicit_type=None, headers=None, cam="liveview"):
    clean = validate_camera_url(url)
    scheme = urllib.parse.urlsplit(clean).scheme.lower()
    if explicit_type in ("rtsp", "rtsps") or scheme in ("rtsp", "rtsps"):
        return {"type": "rtsp", "url": clean, "cam": cam}
    if explicit_type == "http_snapshot":
        return {"type": "http_snapshot", "url": clean, "headers": headers or {}, "cam": cam}
    if explicit_type == "http_mjpeg":
        return {"type": "http_mjpeg", "url": clean, "headers": headers or {}, "cam": cam}
    # Heuristic for bare HTTP(S) URLs: snapshot endpoints vs streaming MJPEG endpoints
    low = clean.lower()
    if any(tok in low for tok in ("snapshot", "snap.jpg", "capture", "camera_proxy", ".jpg", ".jpeg")):
        return {"type": "http_snapshot", "url": clean, "headers": headers or {}, "cam": cam}
    return {"type": "http_mjpeg", "url": clean, "headers": headers or {}, "cam": cam}


def resolve_camera_source(printer, cam=None, printer_num=None):
    """Resolve a printer config dict + camera angle into a unified source descriptor.

    Priority:
      1. Explicit per-angle entry in `printer["cameras"]` dict (or `printer["camera_url"]` for liveview)
      2. Gateway HTTP proxy (`printer["gateway_url"]`)
      3. Direct Bambu LAN (`printer["ip"]` / `printer["lan_ip"]`) using model protocol (:6000 vs :322)
    Returns dict with `type` in {'gateway', 'bambu_tls_jpeg', 'bambu_rtsps', 'rtsp', 'http_mjpeg', 'http_snapshot'}
    or None if no camera source is configured (or if a non-default gateway printer is missing explicit `printer_num`).
    """
    if not isinstance(printer, dict):
        return None
    cam_id = str(cam or "liveview").strip().lower() or "liveview"
    model = printer.get("model") or "P1S"

    # 1. Explicit per-angle `cameras` map or top-level `camera_url`
    cams_cfg = printer.get("cameras")
    if isinstance(cams_cfg, dict) and cam_id in cams_cfg:
        entry = cams_cfg[cam_id]
        if isinstance(entry, str) and entry.strip():
            return _source_from_url(entry, cam=cam_id)
        if isinstance(entry, dict):
            etype = str(entry.get("type") or "").strip().lower() or None
            if etype == "gateway" and printer.get("gateway_url"):
                pass  # fall through to gateway builder below
            elif etype in ("bambu_lan", "bambu_tls_jpeg", "bambu_rtsps"):
                ip = str(entry.get("ip") or printer.get("ip") or printer.get("lan_ip") or "").strip()
                if ip:
                    proto = (
                        "rtsps" if etype == "bambu_rtsps"
                        else ("tls_jpeg" if etype == "bambu_tls_jpeg" else camera_protocol_for_model(model))
                    )
                    return {
                        "type": "bambu_rtsps" if proto == "rtsps" else "bambu_tls_jpeg",
                        "ip": ip,
                        "code": _access_code_from_cfg(entry, printer),
                        "dev_id": entry.get("dev_id") or printer.get("dev_id") or printer.get("serial"),
                        "port": int(entry.get("port") or (RTSPS_PORT if proto == "rtsps" else PORT)),
                        "cam": str(entry.get("cam") or cam_id),
                        "model": model,
                    }
            elif entry.get("url"):
                return _source_from_url(
                    entry["url"], explicit_type=etype, headers=_headers_from_entry(entry), cam=cam_id,
                )

    if cam_id == "liveview" and printer.get("camera_url"):
        return _source_from_url(
            printer["camera_url"],
            explicit_type=(str(printer.get("camera_type") or "").strip().lower() or None),
            headers=_headers_from_entry(printer),
            cam=cam_id,
        )

    # 2. Gateway HTTP snapshot + MJPEG stream
    gw = str(printer.get("gateway_url") or "").rstrip("/")
    if gw:
        raw_pnum = printer_num if printer_num is not None else printer.get("printer_num")
        pnum = None
        if raw_pnum is not None and not isinstance(raw_pnum, bool):
            try:
                cand = int(raw_pnum)
            except (TypeError, ValueError):
                cand = 0
            if cand >= 1:
                pnum = cand
        elif raw_pnum is None:
            pid = str(printer.get("id") or "").strip()
            if not pid or pid == "p1s-default":
                pnum = 1
        if pnum is not None:
            q = ("?cam=" + urllib.parse.quote(cam_id, safe="")) if cam_id != "liveview" else ""
            return {
                "type": "gateway",
                "snapshot_url": "%s/api/v1/printers/%d/camera/snapshot%s" % (gw, pnum, q),
                "stream_url": "%s/api/v1/printers/%d/camera/stream%s" % (gw, pnum, q),
                "cam": cam_id,
            }

    # 3. Direct Bambu LAN (:6000 or RTSPS :322) when IP is configured without a gateway
    lan_ip = str(printer.get("ip") or printer.get("lan_ip") or "").strip()
    if lan_ip:
        proto = camera_protocol_for_model(model)
        return {
            "type": "bambu_rtsps" if proto == "rtsps" else "bambu_tls_jpeg",
            "ip": lan_ip,
            "code": _access_code_from_cfg(printer),
            "dev_id": printer.get("dev_id") or printer.get("serial"),
            "port": int(printer.get("camera_port") or (RTSPS_PORT if proto == "rtsps" else PORT)),
            "cam": cam_id,
            "model": model,
        }

    return None


def open_camera_frames(source, timeout=15.0, refresh_code=False, ffmpeg_bin=None, on_proc=None, on_sock=None):
    """Yield JPEG frames from any normalized source descriptor returned by `resolve_camera_source`."""
    if not isinstance(source, dict):
        raise ValueError("camera source descriptor required")
    stype = source.get("type")
    if stype == "bambu_tls_jpeg":
        yield from tls_jpeg_frames(
            ip=source.get("ip"),
            code=source.get("code"),
            port=source.get("port") or PORT,
            timeout=timeout,
            refresh_code=refresh_code,
            dev_id=source.get("dev_id"),
            on_sock=on_sock,
        )
    elif stype == "bambu_rtsps":
        yield from rtsps_frames(
            ip=source.get("ip"),
            code=source.get("code"),
            cam=source.get("cam") or "liveview",
            port=source.get("port") or RTSPS_PORT,
            timeout=timeout,
            refresh_code=refresh_code,
            dev_id=source.get("dev_id"),
            ffmpeg_bin=ffmpeg_bin,
            on_proc=on_proc,
        )
    elif stype == "rtsp":
        yield from rtsp_url_frames(
            source["url"], timeout=timeout, ffmpeg_bin=ffmpeg_bin, secret=source.get("secret"), on_proc=on_proc,
        )
    elif stype == "http_mjpeg":
        yield from http_mjpeg_frames(
            source["url"], headers=source.get("headers"), timeout=timeout,
        )
    elif stype == "http_snapshot":
        yield from http_mjpeg_frames(
            source["url"], headers=source.get("headers"), timeout=timeout,
            poll_interval=float(source.get("poll_interval") or 0.5),
        )
    elif stype == "gateway":
        yield from http_mjpeg_frames(source["stream_url"], timeout=timeout)
    else:
        raise ValueError("unsupported camera source type: %r" % (stype,))


def fetch_camera_snapshot(source, timeout=5.0, refresh_code=False, ffmpeg_bin=None):
    """Fetch a single JPEG frame from any camera source descriptor -> (jpeg_bytes|None, timestamp_str|None)."""
    if not isinstance(source, dict):
        return None, None
    stype = source.get("type")
    if stype == "gateway":
        return http_snapshot(source["snapshot_url"], timeout=timeout)
    if stype in ("http_snapshot", "http_mjpeg"):
        return http_snapshot(source["url"], headers=source.get("headers"), timeout=timeout)
    gen = open_camera_frames(source, timeout=timeout, refresh_code=refresh_code, ffmpeg_bin=ffmpeg_bin)
    try:
        for jpg in gen:
            return jpg, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    finally:
        try:
            gen.close()
        except Exception:
            pass
    return None, None


def _demand(camera_dir=None):
    cdir = camera_dir or CAMERA_DIR
    try:
        return time.time() - os.path.getmtime(os.path.join(cdir, "want-direct")) < LINGER_S
    except OSError:
        return False


def _unique_tmp(path):
    return "%s.tmp.%d.%d.%s" % (path, os.getpid(), threading.get_ident(), uuid.uuid4().hex[:8])


def _state(camera_dir=None, **kw):
    cdir = camera_dir or CAMERA_DIR
    kw["t"] = time.time()
    dest = os.path.join(cdir, "printer-state.json")
    tmp = _unique_tmp(os.path.join(cdir, ".printer-state"))
    try:
        with open(tmp, "w") as f:
            json.dump(kw, f)
        os.replace(tmp, dest)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise


def _safe_id(device_id):
    raw = str(device_id or "").strip()
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._-")
    if not safe:
        raise ValueError("invalid camera device_id: %r" % (device_id,))
    if safe != raw:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
        safe = "%s_%s" % (safe, digest)
    return safe


def watch(source=None, camera_dir=None, device_id=None):
    source = source or frames
    if camera_dir:
        cdir = camera_dir
    elif device_id:
        cdir = os.path.join(CAMERA_DIR, _safe_id(device_id))
    else:
        cdir = CAMERA_DIR
    os.makedirs(cdir, exist_ok=True)
    out = os.path.join(cdir, "printer.jpg")
    refresh = False
    _state(camera_dir=cdir, status="idle")
    while True:
        if not _demand(cdir):
            time.sleep(1)
            continue
        t0, n = time.time(), 0
        try:
            for jpg in source(refresh_code=refresh):
                refresh = False
                tmp = _unique_tmp(os.path.join(cdir, ".printer.jpg"))
                try:
                    with open(tmp, "wb") as f:
                        f.write(jpg)
                    os.replace(tmp, out)
                except Exception:
                    try:
                        if os.path.exists(tmp):
                            os.unlink(tmp)
                    except OSError:
                        pass
                    raise
                n += 1
                if n == 1 or n % 30 == 0:
                    _state(
                        camera_dir=cdir,
                        status="streaming",
                        frames=n,
                        fps=round(n / max(time.time() - t0, 0.1), 2),
                        bytes=len(jpg),
                    )
                if not _demand(cdir):
                    break
            _state(camera_dir=cdir, status="idle", last_frames=n)
            print(
                time.strftime("%H:%M:%S"),
                "released camera after %d frames (%.1f fps)" % (n, n / max(time.time() - t0, 0.1)),
                flush=True,
            )
        except AuthDropped:
            refresh = True          # next attempt re-reads the code from the cloud
            _state(camera_dir=cdir, status="error", error="dropped after auth (LAN live view off, or code changed)")
            print(time.strftime("%H:%M:%S"), "dropped after auth; will refresh the code", flush=True)
            time.sleep(AUTH_BACKOFF_S if n == 0 else 5)
        except (OSError, ValueError) as e:
            err_safe = redact_credentials(e, secret=_code)
            _state(camera_dir=cdir, status="error", error="%s: %s" % (type(e).__name__, err_safe))
            time.sleep(OFF_BACKOFF_S if n == 0 else 5)
        except Exception as e:          # cloud API trouble etc.: never die, launchd would just restart us
            err_safe = redact_credentials(e, secret=_code)
            _state(camera_dir=cdir, status="error", error="%s: %s" % (type(e).__name__, err_safe))
            print(time.strftime("%H:%M:%S"), "error: %s: %s" % (type(e).__name__, err_safe), flush=True)
            time.sleep(OFF_BACKOFF_S)


def _normalize_gateway_url(url):
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return raw.rstrip("/").lower()
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if not scheme or not host:
        return raw.rstrip("/").lower()
    try:
        port = parts.port
    except ValueError:
        return raw.rstrip("/").lower()
    if port is None:
        if scheme == "http":
            port = 80
        elif scheme == "https":
            port = 443
    host_fmt = "[%s]" % host if ":" in host else host
    netloc = "%s:%d" % (host_fmt, port) if port is not None else host_fmt
    path = (parts.path or "").rstrip("/")
    return "%s://%s%s" % (scheme, netloc, path)


def _load_printers_from_config(config_path=None):
    path = _printers_config_path(config_path)
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    items = data.get("printers") if isinstance(data, dict) else (data if isinstance(data, list) else [])
    return [p for p in items if isinstance(p, dict)], path


def _load_printer_from_config(printer_id, config_path=None):
    items, path = _load_printers_from_config(config_path=config_path)
    for p in items:
        if str(p.get("id") or "") == str(printer_id):
            return p
    raise KeyError("printer_id %r not found in %s" % (printer_id, path))


def _resolve_camera_source_for_config_printer(printer_id, cam="liveview", config_path=None):
    items, path = _load_printers_from_config(config_path=config_path)
    pr = None
    for p in items:
        if str(p.get("id") or "") == str(printer_id):
            pr = p
            break
    if pr is None:
        raise KeyError("printer_id %r not found in %s" % (printer_id, path))
    pnum = None
    if pr.get("printer_num") is None:
        gw = _normalize_gateway_url(pr.get("gateway_url"))
        if gw:
            pid = str(pr.get("id") or "").strip()
            other_peers = [
                p for p in items
                if p is not pr
                and _normalize_gateway_url(p.get("gateway_url")) == gw
                and (not pid or str(p.get("id") or "").strip() != pid)
            ]
            if not other_peers:
                pnum = 1
    return resolve_camera_source(pr, cam=cam, printer_num=pnum)


def main():
    ap = argparse.ArgumentParser(description="BamBuild unified camera client (Bambu LAN :6000/:322, gateway, RTSP, HTTP)")
    ap.add_argument("--printer-id", default=None, help="printer ID from ~/.bambuild/printers.json")
    ap.add_argument("--model", default=None, help="printer model (e.g. P1S, P3C, H2D) to select :6000 vs RTSPS :322")
    ap.add_argument("--cam", default="liveview", help="camera angle (liveview, nozzle, birdseye, or custom ID)")
    ap.add_argument("--ip", default=None, help="explicit printer LAN IP")
    ap.add_argument("--dev-id", default=None, help="explicit Bambu device serial for cloud access code lookup")
    ap.add_argument("--url", default=None, help="external camera URL (rtsp://, rtsps://, http://, https://)")
    ap.add_argument("--out-dir", default=None, help="camera frame output directory for watch mode")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("probe")
    sp = sub.add_parser("snap")
    sp.add_argument("out")
    sub.add_parser("watch")
    a = ap.parse_args()

    if a.url:
        resolved = _source_from_url(a.url, cam=a.cam)
        src = lambda refresh_code=False: open_camera_frames(resolved, refresh_code=refresh_code)
    elif a.printer_id:
        resolved = _resolve_camera_source_for_config_printer(a.printer_id, cam=a.cam)
        if not resolved:
            raise SystemExit("No camera source configured for printer %r cam %r" % (a.printer_id, a.cam))
        src = lambda refresh_code=False: open_camera_frames(resolved, refresh_code=refresh_code)
    elif a.model or a.ip or a.dev_id:
        src = lambda refresh_code=False: stream_frames(
            model=a.model, cam=a.cam, ip=a.ip, dev_id=a.dev_id, refresh_code=refresh_code,
        )
    else:
        src = frames

    if a.cmd == "watch":
        return watch(source=src, camera_dir=a.out_dir, device_id=(a.printer_id or a.dev_id))

    t0, n, first = time.time(), 0, None
    for j in src():
        n += 1
        first = first or j
        if a.cmd == "snap":
            with open(a.out, "wb") as f:
                f.write(j)
            print("saved %d bytes" % len(j))
            return 0
        if time.time() - t0 > 5:
            break
    print(
        "ok: %d frames in %.1fs (%.1f fps), first %d bytes"
        % (n, time.time() - t0, n / max(time.time() - t0, 0.001), len(first or b""))
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
