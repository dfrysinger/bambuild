#!/usr/bin/env python3
"""The P1/A1 chamber camera over the printer's LAN live view (TLS JPEG stream, port 6000).

Works in cloud mode with "LAN Only Liveview" enabled on the printer. The access code comes from the
owner's own cloud device list (bambu_cloud.py's token), is kept in memory only and never printed; the
printer's IP is line 2 of ~/.config/bam-agent/printer. Read-only.

The camera takes ONE client, so `watch` connects only on demand: while the gateway has asked for a
frame in the last LINGER_S (it touches <camera dir>/want-direct on every camera request), and lets go
after, leaving the camera free for Bambu's own apps. Frames go to <camera dir>/printer.jpg (atomic
rename) for the gateway's /camera/stream, /camera/snapshot and latest-frame (no other camera source).

    p1_camera.py probe            # connect, read frames for 5 s, print count + size
    p1_camera.py snap OUT.jpg     # save one frame
    p1_camera.py watch            # the on-demand service (launchd: com.bambu-printer.p1-camera)
"""
import argparse, json, os, re, shutil, socket, ssl, struct, subprocess, sys, time, urllib.parse

try:
    from . import bambu_cloud, status_store
except ImportError:
    _HERE = os.path.dirname(os.path.abspath(__file__))
    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)
    import bambu_cloud  # noqa: E402
    import status_store  # noqa: E402

CONF = os.path.expanduser("~/.config/bam-agent/printer")
_DEFAULT_TOKEN_FILE = status_store.token_file()
TOKEN_FILE = _DEFAULT_TOKEN_FILE


def _token_path():
    return TOKEN_FILE if TOKEN_FILE != _DEFAULT_TOKEN_FILE else status_store.token_file()
CAMERA_DIR = os.environ.get("PRINTER_GATEWAY_CAMERA_DIR") or os.path.expanduser(
    "~/Library/Application Support/printer-gateway/camera")
PORT = 6000
RTSPS_PORT = 322
RTSPS_CAMERA_PATHS = {
    "liveview": "/streaming/live/1",
    "nozzle": "/streaming/live/2",
    "birdseye": "/streaming/live/3",
}
_RTSP_CRED_RE = re.compile(r"(rtsps?://[^:@/\s]+:)([^@/\s]+)(@)", re.I)
LINGER_S = 60          # keep the camera this long after the last request
OFF_BACKOFF_S = 30     # printer off / unreachable
AUTH_BACKOFF_S = 300   # dropped right after auth: LAN live view off, or the code changed

_code = None


def camera_protocol_for_model(model):
    """Return LAN camera streaming protocol for a Bambu printer model: 'tls_jpeg' (:6000) or 'rtsps' (:322)."""
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from bambu_core import printer_specs as _printer_specs
    return _printer_specs.camera_protocol_for_model(model)


def build_rtsps_url(ip, code, port=RTSPS_PORT, cam="liveview", user="bblp"):
    """Build RTSPS :322 LAN live-view URL (for P2S/P3C/X1/X2D/H-series). Never log the returned URL unredacted."""
    cam_key = str(cam or "liveview").strip().lower()
    path = RTSPS_CAMERA_PATHS.get(cam_key, RTSPS_CAMERA_PATHS["liveview"])
    enc_user = urllib.parse.quote(str(user or "bblp"), safe="")
    enc_code = urllib.parse.quote(str(code or ""), safe="")
    return "rtsps://%s:%s@%s:%d%s" % (enc_user, enc_code, str(ip).strip(), int(port), path)


def redact_credentials(text, secret=None):
    """Redact any embedded RTSP(S) password and any raw/URL-encoded access code from log/error strings."""
    s = str(text or "")
    s = _RTSP_CRED_RE.sub(r"\1<REDACTED>\3", s)
    if secret:
        raw = str(secret)
        enc = urllib.parse.quote(raw, safe="")
        if raw:
            s = s.replace(raw, "<REDACTED>")
        if enc and enc != raw:
            s = s.replace(enc, "<REDACTED>")
    return s


def _iter_mjpeg_frames(stream, chunk_size=65536, max_frame_bytes=5_000_000):
    """Extract concatenated JPEG frames (SOI 0xFFD8 .. EOI 0xFFD9) from a binary stream (e.g. ffmpeg stdout)."""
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


def rtsps_frames(ip=None, code=None, cam="liveview", port=RTSPS_PORT, timeout=15,
                 refresh_code=False, ffmpeg_bin=None):
    """Yield JPEG frames over RTSPS :322 via ffmpeg (`-rtsp_transport tcp`), redacting credentials in all errors."""
    ffmpeg = ffmpeg_bin or shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found in PATH; install ffmpeg for RTSPS :322 camera streaming")
    host = ip or printer_ip()
    secret = code if code is not None else access_code(refresh_code)
    url = build_rtsps_url(host, secret, port=port, cam=cam)
    cmd = [
        ffmpeg,
        "-hide_banner", "-loglevel", "error",
        "-rtsp_transport", "tcp",
        "-rw_timeout", str(int(max(1, float(timeout)) * 1_000_000)),
        "-i", url,
        "-f", "image2pipe",
        "-vcodec", "mjpeg",
        "-q:v", "5",
        "pipe:1",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    yielded = 0
    try:
        for jpg in _iter_mjpeg_frames(proc.stdout):
            yielded += 1
            yield jpg
        rc = proc.wait(timeout=5)
        err_raw = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", "replace").strip()
        err_safe = redact_credentials(err_raw, secret=secret)
        if rc != 0 or yielded == 0:
            if re.search(r"401|unauthorized|authentication|forbidden", err_safe, re.I):
                raise AuthDropped("RTSPS authentication failed: %s" % (err_safe or "exit %d" % rc))
            raise ConnectionError("RTSPS stream ended (%s)" % (err_safe or "exit %d" % rc))
    finally:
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
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass


def stream_frames(model=None, cam="liveview", timeout=15, refresh_code=False):
    """Dispatch LAN live-view frame stream based on printer model ('rtsps' :322 vs P1/A1 'tls_jpeg' :6000)."""
    if model and camera_protocol_for_model(model) == "rtsps":
        return rtsps_frames(cam=cam, timeout=timeout, refresh_code=refresh_code)
    return frames(timeout=timeout, refresh_code=refresh_code)


def printer_ip():
    with open(CONF) as f:
        return f.read().splitlines()[1].strip()


def access_code(refresh=False):
    global _code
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


def frames(timeout=15, refresh_code=False):
    """Yield JPEG frames until the connection drops. Connects before asking the cloud for the code,
    so an unreachable printer costs no API call."""
    ip = printer_ip()
    raw = socket.create_connection((ip, PORT), timeout=timeout)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE          # the printer's certificate is self-signed
    with ctx.wrap_socket(raw, server_hostname=ip) as s:
        s.sendall(auth_packet(access_code(refresh_code)))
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


def _demand():
    try:
        return time.time() - os.path.getmtime(os.path.join(CAMERA_DIR, "want-direct")) < LINGER_S
    except OSError:
        return False


def _state(**kw):
    kw["t"] = time.time()
    tmp = os.path.join(CAMERA_DIR, ".printer-state.tmp")
    with open(tmp, "w") as f:
        json.dump(kw, f)
    os.replace(tmp, os.path.join(CAMERA_DIR, "printer-state.json"))


def watch(source=None):
    source = source or frames
    os.makedirs(CAMERA_DIR, exist_ok=True)
    out, tmp = os.path.join(CAMERA_DIR, "printer.jpg"), os.path.join(CAMERA_DIR, ".printer.jpg.tmp")
    refresh = False
    _state(status="idle")
    while True:
        if not _demand():
            time.sleep(1)
            continue
        t0, n = time.time(), 0
        try:
            for jpg in source(refresh_code=refresh):
                refresh = False
                with open(tmp, "wb") as f:
                    f.write(jpg)
                os.replace(tmp, out)
                n += 1
                if n == 1 or n % 30 == 0:
                    _state(status="streaming", frames=n, fps=round(n / max(time.time() - t0, 0.1), 2), bytes=len(jpg))
                if not _demand():
                    break
            _state(status="idle", last_frames=n)
            print(time.strftime("%H:%M:%S"), "released camera after %d frames (%.1f fps)" % (n, n / max(time.time() - t0, 0.1)), flush=True)
        except AuthDropped:
            refresh = True          # next attempt re-reads the code from the cloud
            _state(status="error", error="dropped after auth (LAN live view off, or code changed)")
            print(time.strftime("%H:%M:%S"), "dropped after auth; will refresh the code", flush=True)
            time.sleep(AUTH_BACKOFF_S if n == 0 else 5)
        except (OSError, ValueError) as e:
            err_safe = redact_credentials(e, secret=_code)
            _state(status="error", error="%s: %s" % (type(e).__name__, err_safe))
            time.sleep(OFF_BACKOFF_S if n == 0 else 5)
        except Exception as e:          # cloud API trouble etc.: never die, launchd would just restart us
            err_safe = redact_credentials(e, secret=_code)
            _state(status="error", error="%s: %s" % (type(e).__name__, err_safe))
            print(time.strftime("%H:%M:%S"), "error: %s: %s" % (type(e).__name__, err_safe), flush=True)
            time.sleep(OFF_BACKOFF_S)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default=None, help="printer model (e.g. P1S, P3C, H2D) to select :6000 vs RTSPS :322")
    ap.add_argument("--cam", default="liveview", help="camera angle for RTSPS printers (liveview, nozzle, birdseye)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("probe")
    sp = sub.add_parser("snap"); sp.add_argument("out")
    sub.add_parser("watch")
    a = ap.parse_args()
    src = (lambda refresh_code=False: stream_frames(model=a.model, cam=a.cam, refresh_code=refresh_code)) if a.model else frames
    if a.cmd == "watch":
        return watch(source=src)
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
    print("ok: %d frames in %.1fs (%.1f fps), first %d bytes" % (n, time.time() - t0, n / (time.time() - t0), len(first)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
