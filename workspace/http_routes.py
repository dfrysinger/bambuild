"""HTTP request handler and route dispatch for BamBuild workspace server.

Decoupled from `workspace.server` via explicit hub injection (`make_handler(hub)`
or `Handler` subclass binding `hub` / `_hub_getter`).
"""
import base64
import gzip
import inspect
import json
import mimetypes
import os
import queue
import subprocess  # noqa: F401 (re-exported for test patching compat)
import sys
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler

from bambu_core import platform_paths
from workspace import (
    assembly,
    desktop_routes,
    filaments,
    http_security,
    print_pipeline,
    printers,
    slicer_catalog,
    threemf,
)

DEFAULT_WEB_DIR = os.path.join(os.path.dirname(os.path.realpath(__file__)), "web")

# Backwards-compatible re-exports from extracted leaf modules (`desktop_routes`, `http_security`)
_FFMPEG_INSTALL_LOCK = desktop_routes._FFMPEG_INSTALL_LOCK
_FIREWALL_LOCK = desktop_routes._FIREWALL_LOCK
WINDOWS_FIREWALL_RULE_NAME = desktop_routes.WINDOWS_FIREWALL_RULE_NAME
_CLOUD_PENDING_TTL_S = desktop_routes._CLOUD_PENDING_TTL_S
_CLOUD_PENDING_LOCK = desktop_routes._CLOUD_PENDING_LOCK
_CLOUD_PENDING_BY_HUB = desktop_routes._CLOUD_PENDING_BY_HUB
_get_pending_cloud_login = desktop_routes._get_pending_cloud_login
_set_pending_cloud_login = desktop_routes._set_pending_cloud_login
_clear_pending_cloud_login = desktop_routes._clear_pending_cloud_login
_reveal_file_in_os = desktop_routes._reveal_file_in_os
_add_windows_firewall_rule = desktop_routes._add_windows_firewall_rule

HostPathDeniedError = http_security.HostPathDeniedError
is_within_root = http_security.is_within_root
_is_within_root = http_security.is_within_root
validate_host_path = http_security.validate_host_path
_safe_bambuild_subdirs = http_security._safe_bambuild_subdirs
_canonicalize_host_token = http_security._canonicalize_host_token
_parse_host_header = http_security._parse_host_header
_env_allowed_hosts = http_security._env_allowed_hosts
_detect_lan_ipv4s = http_security._detect_lan_ipv4s
_detect_lan_ipv6s = http_security._detect_lan_ipv6s
_validate_hub_path = http_security._validate_hub_path


def _get_lan_allowed_hosts():
    """Return cached LAN Host allowlist, honoring monkeypatches on `http_routes._detect_lan_ipv4s`."""
    return http_security._get_lan_allowed_hosts(
        detect_ipv4s_fn=_detect_lan_ipv4s,
        detect_ipv6s_fn=_detect_lan_ipv6s,
    )


def _get_tailscale_allowed_hosts():
    """Return cached local Tailscale Host allowlist, honoring monkeypatches on either module."""
    return http_security._get_tailscale_allowed_hosts()


def _sanitize_job_for_caller(job, remote=False):
    """Redact host filesystem handoff_file paths for remote callers while preserving download URL."""
    if not remote or not isinstance(job, dict):
        return job
    out = dict(job)
    if out.get("handoff_file"):
        if not out.get("handoff_filename"):
            out["handoff_filename"] = os.path.basename(str(out["handoff_file"]))
        if not out.get("handoff_download_url") and out.get("handoff_filename"):
            out["handoff_download_url"] = "/api/desktop/handoff/" + urllib.parse.quote(
                str(out["handoff_filename"]), safe=""
            )
        out["handoff_file"] = None
    return out


class _PayloadTooLargeError(Exception):
    """Raised when an HTTP request body exceeds the configured size limit."""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    MAX_JSON_BODY_BYTES = 16 * 1024 * 1024
    MAX_UPLOAD_BODY_BYTES = 256 * 1024 * 1024
    _LOOPBACK_HOSTS = http_security.LOOPBACK_HOSTS
    _LOOPBACK_PEERS = http_security.LOOPBACK_PEERS
    _PROXY_HEADERS = http_security.PROXY_HEADERS

    hub = None
    web_dir = None
    _hub_getter = None
    _web_dir_getter = None

    def _peer_ip(self):
        return http_security.peer_ip_from_address(getattr(self, "client_address", None))

    def _is_remote_request(self):
        """Return True if the request came from a non-loopback peer, through a reverse proxy, or with a non-loopback Host."""
        return http_security.is_remote_request(getattr(self, "client_address", None), self.headers)

    def _is_direct_loopback(self):
        """Return True iff peer is loopback, no proxy headers exist, and Host header is loopback."""
        return http_security.is_direct_loopback(getattr(self, "client_address", None), self.headers)

    def _require_direct_loopback(self):
        """Enforce direct localhost access: loopback peer, no proxy headers, and loopback Host header."""
        if not self._is_direct_loopback():
            self._send_json(403, {"ok": False, "error": "direct localhost access required"})
            return False
        return True

    def _check_host(self, *, head_only=False):
        """Enforce Host header allowlist on every request to block DNS rebinding attacks."""
        try:
            hub = self._hub()
            bind_host = getattr(hub, "bind_host", "127.0.0.1")
        except RuntimeError:
            bind_host = "127.0.0.1"
        ok = http_security.check_host_header(
            self.headers,
            request_version=getattr(self, "request_version", "HTTP/1.1"),
            bind_host=bind_host,
            lan_hosts_fn=_get_lan_allowed_hosts,
            client_address=getattr(self, "client_address", None),
            tailscale_hosts_fn=_get_tailscale_allowed_hosts,
        )
        if ok:
            return True
        if head_only:
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._send_json(403, {"ok": False, "error": "forbidden host"})
        return False

    def _check_origin(self):
        """Reject cross-site and cross-origin (scheme/host/port) requests while keeping same-origin, loopback, and CLI calls working."""
        ok, err = http_security.check_origin_headers(getattr(self, "client_address", None), self.headers)
        if not ok:
            self._send_json(403, {"ok": False, "error": err or "forbidden cross-origin request"})
            return False
        return True

    def _hub(self):
        if self.hub is not None:
            return self.hub
        getter = type(self)._hub_getter
        if getter is not None:
            return getter()
        raise RuntimeError("Handler has no bound WorkspaceHub")

    def _web_dir(self):
        if self.web_dir is not None:
            return self.web_dir
        getter = type(self)._web_dir_getter
        if getter is not None:
            return getter()
        return DEFAULT_WEB_DIR

    def log_message(self, fmt, *args):
        pass

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass

    def _accepts_gzip(self):
        ae = self.headers.get("Accept-Encoding") or ""
        return "gzip" in ae.lower()

    def _send_json(self, code, obj, cache_control="no-store"):
        body = json.dumps(obj, separators=(",", ":"), default=str).encode("utf-8")
        use_gz = self._accepts_gzip() and len(body) > 8192
        if use_gz:
            body = gzip.compress(body, compresslevel=4)
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, code, data, ctype="application/octet-stream", pre_gzip=None, cache_control="no-store", etag=None):
        already_compressed = ctype.startswith(("image/png", "image/jpeg", "image/webp", "video/"))
        use_gz = (not already_compressed) and self._accepts_gzip() and (pre_gzip is not None or len(data) > 16384)
        body = pre_gzip if (use_gz and pre_gzip is not None) else (gzip.compress(data, compresslevel=4) if use_gz else data)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        if etag:
            self.send_header("ETag", etag)
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self, max_bytes=None):
        self._body_read = True
        raw_cl = self.headers.get("Content-Length")
        if raw_cl is None or str(raw_cl).strip() == "":
            n = 0
        else:
            cl_str = str(raw_cl).strip()
            if not (cl_str.isascii() and cl_str.isdigit()):
                self.close_connection = True
                raise ValueError("invalid Content-Length")
            n = int(cl_str)
        limit = self.MAX_JSON_BODY_BYTES if max_bytes is None else int(max_bytes)
        if n > limit:
            self.close_connection = True
            raise _PayloadTooLargeError("request body exceeds %d bytes limit" % limit)
        return self.rfile.read(n) if n > 0 else b""

    def _drain_unread_body(self):
        if getattr(self, "_body_read", False):
            return
        self._body_read = True
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            if n <= 65536:
                try:
                    self.rfile.read(n)
                except OSError:
                    self.close_connection = True
            else:
                self.close_connection = True

    def _read_json(self):
        raw = self._read_body()
        return json.loads(raw) if raw else {}

    def _serve_video_range(self, file_path, head_only=False):
        st = os.stat(file_path)
        size = st.st_size
        etag = '"%x-%x"' % (int(st.st_mtime), size)
        rng = self.headers.get("Range")
        start, end = 0, max(0, size - 1)
        code = 200
        if rng and rng.strip().lower().startswith("bytes="):
            part = rng.strip()[6:].split(",")[0].strip()
            s_str, _, e_str = part.partition("-")
            try:
                if s_str:
                    start = int(s_str)
                    end = int(e_str) if e_str else (size - 1)
                elif e_str:
                    length = int(e_str)
                    if length <= 0:
                        start, end = size, size - 1
                    else:
                        start = max(0, size - length)
                        end = size - 1
                else:
                    start, end = size, size - 1
                if start >= size or start < 0 or end < start:
                    self.send_response(416)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                end = min(end, size - 1)
                code = 206
            except ValueError:
                start, end, code = 0, max(0, size - 1), 200
        length = ((end - start) + 1) if size > 0 else 0
        self.send_response(code)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", self.date_time_string(st.st_mtime))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "private, max-age=3600")
        self.end_headers()
        if head_only or length <= 0:
            return
        with open(file_path, "rb") as fh:
            fh.seek(start)
            rem = length
            while rem > 0:
                chunk = fh.read(min(65536, rem))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    self.close_connection = True
                    break
                rem -= len(chunk)

    def do_HEAD(self):
        if not self._check_host(head_only=True):
            return
        hub = self._hub()
        u = urllib.parse.urlsplit(self.path)
        p = u.path
        if p.startswith("/api/videos/") and p.endswith(".mp4"):
            rel = p[len("/api/videos/"):-len(".mp4")]
            parts_v = [urllib.parse.unquote(x) for x in rel.split("/") if x]
            if len(parts_v) == 2:
                fpath = hub.video_mgr.resolve_clip_path(parts_v[0], parts_v[1])
                if fpath:
                    self._serve_video_range(fpath, head_only=True)
                    return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if p.startswith("/api/videos/") and p.endswith(".jpg"):
            rel = p[len("/api/videos/"):-len(".jpg")]
            parts_v = [urllib.parse.unquote(x) for x in rel.split("/") if x]
            if len(parts_v) == 2:
                fpath = hub.video_mgr.resolve_poster_path(parts_v[0], parts_v[1])
                if fpath:
                    st = os.stat(fpath)
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(st.st_size))
                    self.send_header("Cache-Control", "private, max-age=3600")
                    self.end_headers()
                    return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _proxy_camera_stream(self, pr, cam=None):
        hub = self._hub()
        url = hub.printer_mgr.camera_stream_url(pr, cam=cam)
        if url:
            try:
                req = urllib.request.Request(url, method="GET")
                with urllib.request.urlopen(req, timeout=10.0) as resp:
                    ctype = resp.headers.get("Content-Type") or "multipart/x-mixed-replace; boundary=frame"
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Accel-Buffering", "no")
                    self.end_headers()
                    while True:
                        chunk = resp.read(16384)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as e:
                try:
                    from cloud import camera as cloud_camera
                    msg = cloud_camera.redact_credentials(str(e), secret=(pr or {}).get("access_code"))
                    self._send_json(502, {"ok": False, "error": msg[:160]})
                except Exception:
                    pass
            self.close_connection = True
            return

        src = hub.printer_mgr.resolve_camera_source(pr, cam=cam)
        if not src:
            self._send_json(404, {"ok": False, "error": "camera stream unavailable"})
            return
        from cloud import camera as cloud_camera
        headers_sent = False
        try:
            for jpg in hub.printer_mgr.iter_camera_mjpeg_frames(pr, cam=cam):
                if not headers_sent:
                    self.send_response(200)
                    self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Accel-Buffering", "no")
                    self.end_headers()
                    headers_sent = True
                part_hdr = (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    + ("Content-Length: %d\r\n\r\n" % len(jpg)).encode("ascii")
                )
                self.wfile.write(part_hdr)
                self.wfile.write(jpg)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
            if not headers_sent:
                self._send_json(502, {"ok": False, "error": "camera stream produced no frames"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            if not headers_sent:
                try:
                    msg = cloud_camera.redact_credentials(str(e), secret=src.get("code"))
                    self._send_json(502, {"ok": False, "error": msg[:160]})
                except Exception:
                    pass
        self.close_connection = True

    def _serve_static(self, rel_path):
        raw = str(rel_path or "")
        if (
            "\\" in raw
            or "\x00" in raw
            or ":" in raw
            or platform_paths.is_unc_or_device_path(raw)
        ):
            self._send_json(404, {"ok": False, "error": "not found"})
            return
        rel = raw.lstrip("/") or "index.html"
        if (
            "\\" in rel
            or "\x00" in rel
            or ":" in rel
            or platform_paths.is_unc_or_device_path(rel)
        ):
            self._send_json(404, {"ok": False, "error": "not found"})
            return
        web_root = os.path.realpath(self._web_dir())
        target = os.path.realpath(os.path.join(web_root, rel))
        try:
            in_root = os.path.commonpath([web_root, target]) == web_root
        except ValueError:
            in_root = False
        if not in_root or not os.path.isfile(target):
            self._send_json(404, {"ok": False, "error": "not found"})
            return
        ctype, _ = mimetypes.guess_type(target)
        if target.endswith(".js"):
            ctype = "application/javascript; charset=utf-8"
        elif target.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        elif target.endswith(".html"):
            ctype = "text/html; charset=utf-8"
        elif target.endswith(".webmanifest"):
            ctype = "application/manifest+json; charset=utf-8"
        cacheable_asset = (
            rel.startswith(("assets/", "vendor/"))
            or target.endswith((".png", ".jpg", ".jpeg", ".webp", ".svg", ".ico"))
        )
        etag = None
        cache_control = "no-store"
        if cacheable_asset:
            st = os.stat(target)
            etag = '"%x-%x"' % (int(st.st_mtime), st.st_size)
            cache_control = "public, max-age=86400"
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("Cache-Control", cache_control)
                self.send_header("ETag", etag)
                self.end_headers()
                return
        with open(target, "rb") as fh:
            data = fh.read()
        self._send_bytes(200, data, ctype or "application/octet-stream", cache_control=cache_control, etag=etag)

    def do_GET(self):
        if not self._check_host():
            return
        hub = self._hub()
        u = urllib.parse.urlsplit(self.path)
        p = u.path
        qs = urllib.parse.parse_qs(u.query)

        if p == "/health":
            st = hub.snapshot_state()
            binfo = platform_paths.process_build_info()
            self._send_json(200, {
                "ok": True,
                "app": "bambuild",
                "pid": os.getpid(),
                "clients": st["clients"],
                "mode": st["mode"],
                "file": st["file"],
                "bind_host": getattr(hub, "bind_host", "127.0.0.1"),
                "port": getattr(hub, "bind_port", platform_paths.DEFAULT_WORKSPACE_PORT),
                "platform": sys.platform,
                "managed_by": getattr(hub, "managed_by", "external"),
                "git_sha": binfo["git_sha"],
                "started_at": binfo["started_at"],
                "python_version": binfo["python_version"],
            })
            return
        if p == "/api/desktop/network":
            if not self._check_origin():
                return
            desktop_routes.handle_get_desktop_network(
                self, hub, detect_lan_ipv4s_fn=_detect_lan_ipv4s
            )
            return
        if p == "/api/cloud/status":
            if not self._check_origin():
                return
            if not self._require_direct_loopback():
                return
            desktop_routes.handle_get_cloud_status(self, hub)
            return
        if p == "/api/desktop/capabilities":
            if not self._check_origin():
                return
            desktop_routes.handle_get_desktop_capabilities(self, hub)
            return
        if p.startswith("/api/desktop/handoff/"):
            desktop_routes.handle_get_desktop_handoff(self, p)
            return
        if p == "/api/state":
            self._send_json(200, hub.snapshot_state())
            return
        if p == "/api/events":
            is_rem = self._is_remote_request()
            q = hub.subscribe()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            try:
                init = "event: state\ndata: %s\n\n" % json.dumps(hub.snapshot_state(), separators=(",", ":"))
                self.wfile.write(init.encode("utf-8"))
                self.wfile.flush()
                while True:
                    try:
                        msg = q.get(timeout=15)
                        if is_rem and isinstance(msg, str) and msg.startswith("event: print_job\ndata: "):
                            try:
                                raw_json = msg.split("data: ", 1)[1].strip()
                                parsed_j = json.loads(raw_json)
                                if isinstance(parsed_j, dict):
                                    parsed_j = _sanitize_job_for_caller(parsed_j, remote=True)
                                    msg = "event: print_job\ndata: %s\n\n" % json.dumps(parsed_j, separators=(",", ":"))
                            except Exception:
                                pass
                        self.wfile.write(msg.encode("utf-8"))
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                hub.unsubscribe(q)
            return
        if p == "/api/slice/meta":
            pl_q = qs.get("plate_id", [None])[0]
            meta = hub.slice_meta(plate_id=pl_q)
            cc = "private, max-age=604800, immutable" if (meta and qs.get("v")) else "no-store"
            self._send_json(200 if meta else 404, meta or {"ok": False, "error": "no slice loaded"}, cache_control=cc)
            return
        if p == "/api/slice/3d":
            pl_q = qs.get("plate_id", [None])[0]
            buf = hub.slice_3d_payload(plate_id=pl_q)
            if buf is None:
                self._send_json(404, {"ok": False, "error": "no slice loaded"})
            else:
                gz_buf = hub.get_slice_3d_pre_gzip(buf)
                cc = "private, max-age=604800, immutable" if qs.get("v") else "no-store"
                self._send_bytes(200, buf, "application/octet-stream", pre_gzip=gz_buf, cache_control=cc)
            return
        if p == "/api/telemetry/recent":
            try:
                lim = int(qs.get("limit", ["50"])[0] or 50)
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid limit parameter"})
                return
            lim = max(1, min(10000, lim))
            self._send_json(200, {"ok": True, "events": hub.recent_telemetry(limit=lim)})
            return
        if p == "/api/slice/region":
            try:
                bed_w, bed_d = hub.active_bed_mm()
                rx0 = float(qs.get("x0", ["0"])[0])
                ry0 = float(qs.get("y0", ["0"])[0])
                rx1 = float(qs.get("x1", [str(bed_w)])[0])
                ry1 = float(qs.get("y1", [str(bed_d)])[0])
                lmin = int(qs.get("lmin", ["0"])[0])
                lmax = int(qs.get("lmax", ["999999"])[0])
                max_segs = max(1, min(500_000, int(qs.get("max_segs", ["240000"])[0])))
                inc_int = (qs.get("interior", ["1"])[0] not in ("0", "false", "no"))
                cam_pos = None
                cam_dir = None
                cam_right = None
                cam_up = None
                fov_deg = None
                aspect = None
                if "cx" in qs and "cy" in qs and "cz" in qs:
                    cam_pos = (float(qs["cx"][0]), float(qs["cy"][0]), float(qs["cz"][0]))
                if "dx" in qs and "dy" in qs and "dz" in qs:
                    cam_dir = (float(qs["dx"][0]), float(qs["dy"][0]), float(qs["dz"][0]))
                if "rx" in qs and "ry" in qs and "rz" in qs:
                    cam_right = (float(qs["rx"][0]), float(qs["ry"][0]), float(qs["rz"][0]))
                if "ux" in qs and "uy" in qs and "uz" in qs:
                    cam_up = (float(qs["ux"][0]), float(qs["uy"][0]), float(qs["uz"][0]))
                if "fov" in qs:
                    fov_deg = float(qs["fov"][0])
                if "asp" in qs:
                    aspect = float(qs["asp"][0])
                cam_near = float(qs.get("near", ["0"])[0])
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid region parameters"})
                return
            buf = hub.slice_region_3d_payload(
                rx0, ry0, rx1, ry1, lmin, lmax,
                max_segs=max_segs, include_interior=inc_int,
                cam_pos=cam_pos, cam_dir=cam_dir,
                cam_right=cam_right, cam_up=cam_up,
                fov_deg=fov_deg, aspect=aspect, cam_near=cam_near,
            )
            if buf is None:
                self._send_json(404, {"ok": False, "error": "no slice loaded"})
            else:
                self._send_bytes(200, buf, "application/octet-stream")
            return
        if p.startswith("/api/slice/layer/") and p.endswith("/3d"):
            mid = p[len("/api/slice/layer/"):-len("/3d")]
            try:
                ln = int(mid)
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid layer number"})
                return
            buf = hub.slice_layer_3d_payload(ln)
            if buf is None:
                self._send_json(404, {"ok": False, "error": "layer not found"})
            else:
                self._send_bytes(200, buf, "application/octet-stream")
            return
        if p.startswith("/api/slice/layer/") and p.endswith("/gcode"):
            mid = p[len("/api/slice/layer/"):-len("/gcode")]
            try:
                ln = int(mid)
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid layer number"})
                return
            data = hub.slice_layer_gcode(ln)
            self._send_json(200 if data else 404, data or {"ok": False, "error": "layer gcode not found"})
            return
        if p.startswith("/api/slice/layer/"):
            try:
                ln = int(p.rsplit("/", 1)[-1])
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid layer number"})
                return
            inc_supp = (qs.get("support", ["0"])[0] in ("1", "true", "yes"))
            data = hub.slice_layer_payload(ln, include_support=inc_supp)
            self._send_json(200 if data else 404, data or {"ok": False, "error": "layer not found"})
            return
        if p == "/api/projects/recent":
            self._send_json(200, hub.list_recent_projects())
            return
        if p == "/api/fs/list":
            raw_path = qs.get("path", [None])[0]
            try:
                self._send_json(200, hub.fs_list(raw_path, remote=self._is_remote_request()))
            except HostPathDeniedError as exc:
                self._send_json(403, {"ok": False, "error": str(exc)})
            except (FileNotFoundError, ValueError) as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return
        if p == "/api/fs/favorites":
            self._send_json(200, hub.fs_list_favorites(remote=self._is_remote_request()))
            return
        if p == "/api/project/details":
            proj_q = qs.get("project_id", [None])[0]
            res = hub.project_details(project_id=proj_q)
            self._send_json(200 if res.get("ok") else 404, res)
            return
        if p == "/api/project/aux":
            proj_q = qs.get("project_id", [None])[0]
            rel_q = qs.get("path", [None])[0]
            hit = hub.project_aux(rel_q, project_id=proj_q)
            if hit is None:
                self._send_json(404, {"ok": False, "error": "attachment not found"})
                return
            raw, ctype, fname, inline_safe = hit
            safe_fn = fname.replace('"', "").replace("\r", "").replace("\n", "")
            disp = f'inline; filename="{safe_fn}"' if inline_safe else f'attachment; filename="{safe_fn}"'
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Content-Disposition", disp)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "private, max-age=3600" if qs.get("v") else "no-store")
            self.end_headers()
            self.wfile.write(raw)
            return
        if p == "/api/assembly/thumb":
            proj_q = qs.get("project_id", [None])[0]
            png = hub.assembly_thumb(project_id=proj_q)
            if png is None:
                self._send_json(404, {"ok": False, "error": "assembly thumbnail not found"})
            else:
                cc = "private, max-age=3600, immutable" if qs.get("v") else "no-store"
                self._send_bytes(200, png, "image/png", cache_control=cc)
            return
        if p == "/api/render/3d":
            try:
                world_q = (qs.get("world", [""])[0] or "").strip() or None
                pl_q = (qs.get("plate_id", [""])[0] or "").strip() or None
                view_q = (qs.get("view", ["iso"])[0] or "iso").strip()
                az_q = float(qs["azim"][0]) if "azim" in qs and qs["azim"][0] != "" else None
                el_q = float(qs["elev"][0]) if "elev" in qs and qs["elev"][0] != "" else None
                cam_p = [float(x) for x in qs["cam_pos"][0].split(",")] if qs.get("cam_pos", [""])[0] else None
                cam_t = [float(x) for x in qs["cam_target"][0].split(",")] if qs.get("cam_target", [""])[0] else None
                w_q = max(64, min(2048, int(qs.get("width", ["960"])[0] or 960)))
                h_q = max(64, min(2048, int(qs.get("height", ["720"])[0] or 720)))
                pids_raw = (qs.get("part_ids", [""])[0] or "").strip()
                pids_q = [x.strip() for x in pids_raw.split(",") if x.strip()] if pids_raw else None
                exp_q = float(qs.get("explode", ["0"])[0] or 0.0)
                pins_q = (qs.get("pins", ["1"])[0] not in ("0", "false", "no"))
                grid_q = (qs.get("grid", ["1"])[0] not in ("0", "false", "no"))
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": "invalid render parameters: %s" % exc})
                return
            png = hub.render_3d_view(
                world=world_q,
                plate_id=pl_q,
                view=view_q,
                azim_deg=az_q,
                elev_deg=el_q,
                camera_pos=cam_p,
                camera_target=cam_t,
                width=w_q,
                height=h_q,
                part_ids=pids_q,
                explode=exp_q,
                show_pins=pins_q,
                show_grid=grid_q,
            )
            if png is None:
                self._send_json(404, {"ok": False, "error": "no 3D model or assembly loaded"})
            else:
                self._send_bytes(200, png, "image/png", cache_control="no-store")
            return
        if p == "/api/parts/thumb":
            scope_q = qs.get("scope", ["plate"])[0]
            pl_q = qs.get("plate_id", [None])[0]
            ids_raw = qs.get("ids", [""])[0]
            pids = [x for x in ids_raw.split(",") if x]
            png = hub.part_thumb(scope_q, pids, plate_id=pl_q)
            if png is None:
                self._send_json(404, {"ok": False, "error": "part thumbnail not found"})
            else:
                cc = "private, max-age=3600, immutable" if qs.get("v") else "no-store"
                self._send_bytes(200, png, "image/png", cache_control=cc)
            return
        if p == "/api/assembly/meta":
            proj_q = (qs.get("project_id", [""])[0] or "").strip() or None
            meta, conflict = hub.assembly_meta_scoped(project_id=proj_q)
            if conflict:
                self._send_json(409, {"ok": False, "error": "assembly project mismatch"}, cache_control="no-store")
                return
            cc = "private, max-age=604800, immutable" if (meta and qs.get("v")) else "no-store"
            self._send_json(200 if meta else 404, meta or {"ok": False, "error": "no assembly loaded"}, cache_control=cc)
            return
        if p == "/api/assembly/subparts":
            pid_q = (qs.get("part_id", [""])[0] or "").strip() or None
            res = hub.assembly_subparts(part_id=pid_q)
            self._send_json(200 if res.get("ok") else 404, res)
            return
        if p == "/api/assembly/features":
            pid_q = (qs.get("part_id", [""])[0] or "").strip() or None
            hf_raw = (qs.get("hinges_for", [""])[0] or "").strip()
            hf_q = [x.strip() for x in hf_raw.split(",") if x.strip()] if hf_raw else None
            w_q = (qs.get("world", [""])[0] or "").strip() or None
            pl_q = (qs.get("plate_id", [""])[0] or "").strip() or None
            sg_raw = (qs.get("skip_group", [""])[0] or "").strip().lower()
            sg_q = sg_raw in ("1", "true", "yes")
            res = hub.assembly_features(part_id=pid_q, hinges_for=hf_q, world=w_q, plate_id=pl_q, skip_group=sg_q)
            self._send_json(200 if res.get("ok") else 404, res)
            return
        if p.startswith("/api/assembly/mesh/"):
            pid = urllib.parse.unquote(p[len("/api/assembly/mesh/"):])
            proj_q = (qs.get("project_id", [""])[0] or "").strip() or None
            buf, conflict = hub.assembly_buffer_scoped(pid, project_id=proj_q)
            if conflict:
                self._send_json(409, {"ok": False, "error": "assembly project mismatch"}, cache_control="no-store")
                return
            if buf is None:
                self._send_json(404, {"ok": False, "error": "part buffer not found"}, cache_control="no-store")
            else:
                cc = "private, max-age=604800, immutable" if qs.get("v") else "no-store"
                self._send_bytes(200, buf, "application/octet-stream", pre_gzip=hub.get_pre_gzip(buf), cache_control=cc)
            return
        if p == "/api/print/meta":
            pl_q = qs.get("plate_id", [None])[0]
            meta = hub.print_meta(plate_id=pl_q)
            cc = "private, max-age=604800, immutable" if (meta and qs.get("v")) else "no-store"
            self._send_json(200 if meta else 404, meta or {"ok": False, "error": "no print plate mesh loaded"}, cache_control=cc)
            return
        if p.startswith("/api/print/mesh/"):
            pid = urllib.parse.unquote(p[len("/api/print/mesh/"):])
            pl_q = qs.get("plate_id", [None])[0]
            buf = hub.print_buffer(pid, plate_id=pl_q)
            if buf is None:
                self._send_json(404, {"ok": False, "error": "plate mesh buffer not found"})
            else:
                cc = "private, max-age=604800, immutable" if qs.get("v") else "no-store"
                self._send_bytes(200, buf, "application/octet-stream", pre_gzip=hub.get_pre_gzip(buf), cache_control=cc)
            return
        if p.startswith("/api/plates/") and p.endswith("/thumb"):
            pl_id = urllib.parse.unquote(p[len("/api/plates/"):-len("/thumb")])
            png = hub.plate_thumb(pl_id)
            if png is None:
                self._send_json(404, {"ok": False, "error": "thumbnail not found"})
            else:
                cc = "private, max-age=3600, immutable" if qs.get("v") else "no-store"
                self._send_bytes(200, png, "image/png", cache_control=cc)
            return
        if p == "/api/assembly/gltf":
            proj_q = (qs.get("project_id", [""])[0] or "").strip() or None
            meta, conflict = hub.assembly_meta_scoped(project_id=proj_q)
            if conflict:
                self._send_json(409, {"ok": False, "error": "assembly project mismatch"}, cache_control="no-store")
                return
            if not meta or meta["format"] != "gltf":
                self._send_json(404, {"ok": False, "error": "no gltf loaded"}, cache_control="no-store")
                return
            gltf_path = _validate_hub_path(hub, meta["file"], purpose="read", remote=self._is_remote_request())
            is_glb = gltf_path.lower().endswith(".glb")
            ctype = "model/gltf-binary" if is_glb else "model/gltf+json"
            st_size = os.path.getsize(gltf_path)
            if st_size > self.MAX_UPLOAD_BODY_BYTES:
                raise _PayloadTooLargeError("gltf file too large")
            with open(gltf_path, "rb") as fh:
                head = fh.read(4)
                if is_glb:
                    if head != b"glTF":
                        raise ValueError("invalid GLB binary header")
                else:
                    if not head.lstrip().startswith(b"{"):
                        raise ValueError("invalid glTF JSON header")
                data = head + fh.read()
            self._send_bytes(200, data, ctype)
            return
        if p == "/api/filaments":
            refresh = (qs.get("refresh", ["0"])[0] == "1")
            pr_id = (qs.get("printer_id", [""])[0] or "").strip() or None
            cat = hub.get_catalog(refresh=refresh)
            self._send_json(200, {
                "ok": True,
                "ams": hub.get_selected_printer_ams_spools(printer_id=pr_id),
                "my_spools": filaments.load_my_spools(),
                "catalog": cat,
            })
            return
        if p == "/api/filaments/profiles":
            mat = (qs.get("material", ["ALL"])[0] or "ALL")
            p_model = (qs.get("printer_model", [""])[0] or "").strip() or None
            if not p_model:
                pr_id = (qs.get("printer_id", [""])[0] or "").strip() or None
                if pr_id:
                    try:
                        p_model = hub.printer_mgr.get(pr_id).get("model")
                    except KeyError:
                        pass
            profs = filaments.load_bambu_profiles(material=mat, printer_model=p_model)
            slim = [
                {k: v for k, v in pr.items() if k != "resolved"}
                for pr in profs
            ]
            self._send_json(200, {"ok": True, "material": mat, "count": len(slim), "profiles": slim})
            return
        if p == "/api/plates/violations":
            pl_id = (qs.get("plate_id", [""])[0] or None)
            self._send_json(200, {"ok": True, "violations": hub.get_plate_violations(pl_id)})
            return
        if p == "/api/plates/settings":
            pl_id = (qs.get("plate_id", [""])[0] or None)
            q_s = (qs.get("query", [""])[0] or None)
            keys_raw = (qs.get("keys", [""])[0] or "").strip()
            keys_q = [x.strip() for x in keys_raw.split(",") if x.strip()] if keys_raw else None
            oid_q = (qs.get("object_id", [""])[0] or "").strip() or None
            pid_q = (qs.get("part_id", [""])[0] or "").strip() or None
            sc_q = (qs.get("scope", [""])[0] or "").strip() or None
            try:
                self._send_json(200, hub.get_slicer_settings(
                    plate_id=pl_id, query=q_s, keys=keys_q, object_id=oid_q, scope=sc_q, part_id=pid_q,
                ))
            except (KeyError, ValueError) as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return
        if p == "/api/slicer/engines":
            inc_unavail = (qs.get("all", [""])[0] or "").strip().lower() in ("1", "true", "yes")
            self._send_json(200, hub.list_slicer_engines(include_unavailable=inc_unavail))
            return
        if p == "/api/slicer/schema":
            pl_id = (qs.get("plate_id", [""])[0] or None)
            pr_id = (qs.get("printer_id", [""])[0] or None)
            sc_q = (qs.get("scope", [""])[0] or "").strip() or None
            eng_q = (qs.get("slicer_engine", [""])[0] or "").strip() or None
            self._send_json(200, hub.get_slicer_schema(plate_id=pl_id, printer_id=pr_id, scope=sc_q, slicer_engine=eng_q))
            return
        if p.startswith("/api/slicer/help-media/"):
            from workspace import slicer_catalog as _sc
            from bambu_core import slicer_engines as _se
            key_raw = urllib.parse.unquote(p[len("/api/slicer/help-media/"):]).strip()
            eng_q = (qs.get("engine", [""])[0] or "").strip() or None
            eff_ap = None
            allowed_tooltip_roots = []
            if eng_q:
                try:
                    eng_rec = _se.get_slicer_engine(eng_q)
                except ValueError:
                    self._send_json(404, {"ok": False, "error": "help media not found"})
                    return
                eff_ap = eng_rec.get("app_path")
                if not eff_ap or not _se.is_allowed_slicer_app_path(eff_ap):
                    self._send_json(403, {"ok": False, "error": "slicer engine path not allowed"})
                    return
                eff_tt = platform_paths.slicer_tooltip_images_dir(eff_ap)
                if eff_tt:
                    allowed_tooltip_roots.append(os.path.realpath(eff_tt))
            default_ap = os.environ.get("BSGUI_APP") or _sc.DEFAULT_APP_PATH
            if default_ap and _se.is_allowed_slicer_app_path(default_ap):
                def_tt = platform_paths.slicer_tooltip_images_dir(default_ap)
                if def_tt:
                    tr = os.path.realpath(def_tt)
                    if tr not in allowed_tooltip_roots:
                        allowed_tooltip_roots.append(tr)
            if not allowed_tooltip_roots:
                self._send_json(403, {"ok": False, "error": "slicer engine path not allowed"})
                return
            media_path, mime = _sc.resolve_help_media_path(key_raw, app_path=eff_ap)
            if not media_path or not mime:
                self._send_json(404, {"ok": False, "error": "help media not found"})
                return
            media_real = os.path.realpath(media_path)
            if not any(
                http_security.is_within_root(media_real, tr) and media_real != tr
                for tr in allowed_tooltip_roots
            ):
                self._send_json(403, {"ok": False, "error": "help media outside tooltip directory"})
                return
            try:
                with open(media_real, "rb") as fh:
                    blob = fh.read()
            except OSError:
                self._send_json(404, {"ok": False, "error": "help media unreadable"})
                return
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(blob)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(blob)
            return
        if p == "/api/slicer/state":
            pl_id = (qs.get("plate_id", [""])[0] or None)
            oid_q = (qs.get("object_id", [""])[0] or "").strip() or None
            pid_q = (qs.get("part_id", [""])[0] or "").strip() or None
            try:
                self._send_json(200, hub.get_slicer_state(plate_id=pl_id, object_id=oid_q, part_id=pid_q))
            except (KeyError, ValueError) as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
            return
        if p == "/api/printers/capabilities":
            self._send_json(200, hub.printer_capabilities_matrix())
            return
        if p == "/api/printers/models":
            self._send_json(200, {"ok": True, "models": printers.list_supported_models()})
            return
        if p == "/api/printers/discover-lan":
            if not self._check_origin():
                return
            sec_site = str(self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_site == "cross-site":
                self._send_json(403, {"ok": False, "error": "forbidden cross-site request"})
                return
            try:
                t_s = max(0.5, min(5.0, float(qs.get("timeout", ["3.0"])[0])))
            except ValueError:
                t_s = 3.0
            self._send_json(200, hub.printer_mgr.discover_lan_printers(timeout_s=t_s))
            return
        if p == "/api/printers":
            self._send_json(200, {
                "ok": True,
                "selected_printer_id": hub.orchestrator.selected_printer_id,
                "owned_wake_printers": sorted(hub.orchestrator.owned_wake_printers),
                "printers": hub.printer_mgr.list_public(),
            })
            return
        if p.startswith("/api/printers/") and p.endswith("/status"):
            pr_id = urllib.parse.unquote(p[len("/api/printers/"):-len("/status")])
            try:
                pr = hub.printer_mgr.get(pr_id)
            except KeyError as e:
                self._send_json(404, {"ok": False, "error": str(e)})
                return
            st = hub.printer_mgr.get_status(pr, include_plug=True)
            job = hub.orchestrator.reconcile_job_with_status(pr["id"], st)
            job = _sanitize_job_for_caller(job, remote=self._is_remote_request())
            self._send_json(200, {"ok": True, "status": st, "job": job})
            return
        if p.startswith("/api/printers/") and p.endswith("/dashboard"):
            pr_id = urllib.parse.unquote(p[len("/api/printers/"):-len("/dashboard")])
            try:
                dash = hub.get_printer_dashboard(pr_id)
                if isinstance(dash, dict):
                    dash = dict(dash)
                    dash["job"] = _sanitize_job_for_caller(
                        dash.get("job"), remote=self._is_remote_request()
                    )
                self._send_json(200, dash)
            except KeyError as e:
                self._send_json(404, {"ok": False, "error": str(e)})
            return
        if p.startswith("/api/printers/") and p.endswith("/camera/snapshot"):
            pr_id = urllib.parse.unquote(p[len("/api/printers/"):-len("/camera/snapshot")])
            try:
                pr = hub.printer_mgr.get(pr_id)
            except KeyError as e:
                self._send_json(404, {"ok": False, "error": str(e)})
                return
            cam = (qs.get("cam", [""])[0] or None)
            jpg, stamp = hub.printer_mgr.fetch_camera_snapshot(pr, cam=cam)
            if not jpg:
                self._send_json(404, {"ok": False, "error": "no camera frame"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(jpg)))
            if stamp:
                self.send_header("X-Camera-Timestamp", str(stamp))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(jpg)
            return
        if p.startswith("/api/printers/") and p.endswith("/camera/stream"):
            pr_id = urllib.parse.unquote(p[len("/api/printers/"):-len("/camera/stream")])
            try:
                pr = hub.printer_mgr.get(pr_id)
            except KeyError as e:
                self._send_json(404, {"ok": False, "error": str(e)})
                return
            cam = (qs.get("cam", [""])[0] or None)
            self._proxy_camera_stream(pr, cam=cam)
            return
        if p.startswith("/api/printers/") and p.endswith("/active-slice3d"):
            pr_id = urllib.parse.unquote(p[len("/api/printers/"):-len("/active-slice3d")])
            try:
                blob = hub.get_active_print_3d(pr_id, kind="slice3d")
            except KeyError as e:
                self._send_json(404, {"ok": False, "error": str(e)})
                return
            if blob is None:
                self._send_json(404, {"ok": False, "error": "no active print slice3d"})
                return
            self._send_bytes(200, blob, "application/octet-stream", pre_gzip=hub.get_pre_gzip(blob))
            return
        if p.startswith("/api/printers/") and p.endswith("/active-mesh"):
            pr_id = urllib.parse.unquote(p[len("/api/printers/"):-len("/active-mesh")])
            try:
                meta = hub.get_active_print_3d(pr_id, kind="mesh_meta")
            except KeyError as e:
                self._send_json(404, {"ok": False, "error": str(e)})
                return
            if meta is None:
                self._send_json(404, {"ok": False, "error": "no active print mesh"})
                return
            self._send_json(200, meta)
            return
        if p.startswith("/api/printers/") and "/active-mesh-part/" in p:
            head, pid_enc = p.split("/active-mesh-part/", 1)
            pr_id = urllib.parse.unquote(head[len("/api/printers/"):])
            part_id = urllib.parse.unquote(pid_enc)
            try:
                buf = hub.get_active_print_3d(pr_id, kind="mesh_part", part_id=part_id)
            except KeyError as e:
                self._send_json(404, {"ok": False, "error": str(e)})
                return
            if buf is None:
                self._send_json(404, {"ok": False, "error": "no active print mesh part"})
                return
            self._send_bytes(200, buf, "application/octet-stream", pre_gzip=hub.get_pre_gzip(buf))
            return
        if p.startswith("/api/printers/") and p.endswith("/auto-power"):
            pr_id = urllib.parse.unquote(p[len("/api/printers/"):-len("/auto-power")])
            try:
                pr = hub.printer_mgr.get(pr_id)
                pr_id = pr["id"]
            except KeyError as e:
                self._send_json(404, {"ok": False, "error": str(e)})
                return
            self._send_json(200, {"ok": True, "auto_power": hub.auto_power.get_state(pr_id)})
            return
        if p.startswith("/api/printers/") and p.endswith("/calibration"):
            pr_id = urllib.parse.unquote(p[len("/api/printers/"):-len("/calibration")])
            try:
                payload = hub.calib_store.get_payload(pr_id, require_known=True)
            except KeyError as e:
                self._send_json(404, {"ok": False, "error": str(e)})
                return
            self._send_json(200, {"ok": True, **payload})
            return
        if p.startswith("/api/printers/") and p.endswith("/videos"):
            pr_id = urllib.parse.unquote(p[len("/api/printers/"):-len("/videos")])
            self._send_json(200, {
                "ok": True,
                "video": hub.video_mgr.get_status(pr_id),
                "clips": hub.video_mgr.list_clips(pr_id, limit=20),
            })
            return
        if p == "/api/printers/overview":
            if not self._check_origin():
                return
            sec_site = str(self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if getattr(hub, "cloud_sync_enabled", False) and qs.get("sync", ["1"])[0] != "0" and sec_site != "cross-site":
                hub.sync_cloud_printers_async(force=False, min_interval_s=20.0)
            pr_list = []
            pr_snap = hub.printer_mgr.list_printers_snapshot()
            for pr in pr_snap:
                st = hub.printer_mgr.get_status_cached(pr)
                entry = hub.printer_mgr.public_printer(pr)
                entry.update({
                    "connected": bool(st.get("connected")),
                    "state": st.get("state") or "UNKNOWN",
                    "stage_label": st.get("stage_label") or "",
                    "progress": st.get("progress"),
                    "busy": bool(st.get("busy")),
                    "drying": bool(st.get("drying")),
                    "plug_state": st.get("plug_state") or "UNKNOWN",
                    "subtask_name": st.get("subtask_name") or "",
                    "status_pending": bool(st.get("status_pending")),
                    "status_refreshing": bool(st.get("status_refreshing")),
                })
                pr_list.append(entry)
            hist_count = len(hub.video_mgr.list_history(limit=200))
            has_active_job = hub.orchestrator.has_active_job()
            self._send_json(200, {
                "ok": True,
                "selected_printer_id": hub.orchestrator.selected_printer_id,
                "printers": pr_list,
                "history_count": hist_count,
                "has_active_job": has_active_job,
            })
            return
        if p == "/api/history":
            pr_f = (qs.get("printer_id", [""])[0] or None)
            kind_f = (qs.get("kind", [""])[0] or None)
            try:
                lim = max(1, min(200, int(qs.get("limit", ["50"])[0])))
            except ValueError:
                lim = 50
            all_items = hub.video_mgr.list_history(limit=None)
            pr_counts = {}
            for entry in all_items:
                ep = entry.get("printer_id") or ""
                if ep:
                    pr_counts[ep] = pr_counts.get(ep, 0) + 1
            if pr_f or kind_f:
                items = [
                    x for x in all_items
                    if (not pr_f or x.get("printer_id") == pr_f)
                    and (not kind_f or x.get("kind") == kind_f)
                ][:lim]
            else:
                items = all_items[:lim]
            self._send_json(200, {
                "ok": True,
                "items": items,
                "printers": hub.printer_mgr.list_public(),
                "printer_counts": pr_counts,
                "total": len(items),
                "total_all": len(all_items),
            })
            return
        if p.startswith("/api/history/"):
            rel = p[len("/api/history/"):]
            parts_h = [urllib.parse.unquote(x) for x in rel.split("/") if x]
            if len(parts_h) == 2:
                detail = hub.video_mgr.get_history_detail(parts_h[0], parts_h[1])
                if detail:
                    self._send_json(200, {"ok": True, "item": detail})
                    return
            elif len(parts_h) == 3 and parts_h[2] == "slice3d":
                fpath = hub.video_mgr.resolve_slice3d_path(parts_h[0], parts_h[1])
                if fpath:
                    try:
                        with open(fpath, "rb") as fh:
                            raw_gz = fh.read()
                        if self._accepts_gzip():
                            self.send_response(200)
                            self.send_header("Content-Type", "application/octet-stream")
                            self.send_header("Content-Encoding", "gzip")
                            self.send_header("Vary", "Accept-Encoding")
                            self.send_header("Content-Length", str(len(raw_gz)))
                            self.send_header("Cache-Control", "private, max-age=86400")
                            self.end_headers()
                            self.wfile.write(raw_gz)
                        else:
                            raw = gzip.decompress(raw_gz)
                            self._send_bytes(200, raw, "application/octet-stream", cache_control="private, max-age=86400")
                        return
                    except (OSError, EOFError, gzip.BadGzipFile):
                        pass
            self._send_json(404, {"ok": False, "error": "history item not found"})
            return
        if p.startswith("/api/videos/") and p.endswith(".jpg"):
            rel = p[len("/api/videos/"):-len(".jpg")]
            parts_v = [urllib.parse.unquote(x) for x in rel.split("/") if x]
            if len(parts_v) == 2:
                fpath = hub.video_mgr.resolve_poster_path(parts_v[0], parts_v[1])
                if fpath:
                    with open(fpath, "rb") as fh:
                        data = fh.read()
                    self._send_bytes(200, data, "image/jpeg", cache_control="private, max-age=3600")
                    return
            self._send_json(404, {"ok": False, "error": "poster not found"})
            return
        if p.startswith("/api/videos/") and p.endswith(".mp4"):
            rel = p[len("/api/videos/"):-len(".mp4")]
            parts_v = [urllib.parse.unquote(x) for x in rel.split("/") if x]
            if len(parts_v) == 2:
                fpath = hub.video_mgr.resolve_clip_path(parts_v[0], parts_v[1])
                if fpath:
                    self._serve_video_range(fpath)
                    return
            self._send_json(404, {"ok": False, "error": "video clip not found"})
            return
        if p == "/api/print/context":
            pl_id = (qs.get("plate_id", [""])[0] or None)
            pr_id = (qs.get("printer_id", [""])[0] or None)
            fresh = (qs.get("fresh", ["0"])[0] == "1")
            try:
                ctx = hub.get_print_context(plate_id=pl_id, printer_id=pr_id, fresh=fresh)
                if self._is_remote_request() and isinstance(ctx, dict) and isinstance(ctx.get("job"), dict):
                    ctx = dict(ctx)
                    ctx["job"] = _sanitize_job_for_caller(ctx["job"], remote=True)
                self._send_json(200, ctx)
            except KeyError as e:
                self._send_json(404, {"ok": False, "error": str(e)})
            return
        if p == "/api/print/job":
            pr_id = (qs.get("printer_id", [""])[0] or None)
            job = _sanitize_job_for_caller(hub.orchestrator.get_job(pr_id), remote=self._is_remote_request())
            self._send_json(200, {"ok": True, "job": job})
            return
        if u.netloc or platform_paths.is_unc_or_device_path(self.path):
            self._send_json(404, {"ok": False, "error": "not found"})
            return
        self._serve_static(p)

    def do_POST(self):
        hub = self._hub()
        self._body_read = False
        u = urllib.parse.urlsplit(self.path)
        p = u.path
        qs = urllib.parse.parse_qs(u.query)
        try:
            if not self._check_host():
                return
            if not self._check_origin():
                return
            if p == "/api/desktop/network":
                if not self._require_direct_loopback():
                    return
                desktop_routes.handle_post_desktop_network(self, hub)
                return
            if p == "/api/cloud/login":
                if not self._require_direct_loopback():
                    return
                desktop_routes.handle_post_cloud_login(self, hub)
                return
            if p == "/api/cloud/verify":
                if not self._require_direct_loopback():
                    return
                desktop_routes.handle_post_cloud_verify(self, hub)
                return
            if p == "/api/cloud/logout":
                if not self._require_direct_loopback():
                    return
                desktop_routes.handle_post_cloud_logout(self, hub)
                return
            if p == "/api/desktop/install-ffmpeg":
                if not self._require_direct_loopback():
                    return
                desktop_routes.handle_post_desktop_install_ffmpeg(
                    self, hub, install_lock=_FFMPEG_INSTALL_LOCK
                )
                return
            if p == "/api/desktop/firewall":
                if not self._require_direct_loopback():
                    return
                desktop_routes.handle_post_desktop_firewall(
                    self,
                    hub,
                    add_firewall_rule_fn=_add_windows_firewall_rule,
                    firewall_lock=_FIREWALL_LOCK,
                )
                return
            if p == "/api/desktop/reveal-handoff":
                if not self._require_direct_loopback():
                    return
                desktop_routes.handle_post_desktop_reveal_handoff(
                    self, hub, reveal_file_fn=_reveal_file_in_os
                )
                return
            if p == "/api/telemetry":
                self._send_json(200, hub.record_telemetry(self._read_json()))
                return
            if p == "/api/open":
                body = self._read_json()
                fp = _validate_hub_path(hub, body["file"], purpose="read", remote=self._is_remote_request())
                raw_ap = body.get("append_plate")
                ap_opt = None if raw_ap is None else bool(raw_ap)
                st = hub.open_file(
                    fp, mode=body.get("mode"), plate=body.get("plate"),
                    world=body.get("world"), append_plate=ap_opt,
                )
                self._send_json(200, {"ok": True, "state": st})
                return
            if p == "/api/projects/open":
                body = self._read_json()
                fp = _validate_hub_path(hub, body["path"], purpose="read", remote=self._is_remote_request())
                st = hub.open_file(
                    fp,
                    world=body.get("world") or "print",
                    append_plate=bool(body.get("append", True)),
                    resume_working=bool(body.get("resume_working", True)),
                )
                self._send_json(200, {"ok": True, "state": st})
                return
            if p == "/api/projects/close":
                body = self._read_json()
                self._send_json(200, hub.close_project(body.get("project_id")))
                return
            if p == "/api/projects/revert":
                body = self._read_json()
                self._send_json(200, hub.revert_project(body.get("project_id")))
                return
            if p == "/api/projects/rename":
                body = self._read_json()
                self._send_json(200, hub.rename_project(body.get("project_id"), body.get("name")))
                return
            if p == "/api/project/details":
                body = self._read_json()
                updates = body.get("updates") if isinstance(body.get("updates"), dict) else {
                    k: v for k, v in body.items() if k != "project_id"
                }
                self._send_json(200, hub.update_project_details(updates, project_id=body.get("project_id")))
                return
            if p == "/api/project/aux":
                body = self._read_json()
                rel_path = body.get("path")
                if not rel_path:
                    raise ValueError("path is required (e.g. Auxiliaries/Assembly Guide/guide.md)")
                if body.get("render_view"):
                    rv = body["render_view"] if isinstance(body["render_view"], dict) else {"view": str(body["render_view"])}
                    data_bytes = hub.render_3d_view(
                        world=rv.get("world"),
                        plate_id=rv.get("plate_id"),
                        view=rv.get("view", "iso"),
                        azim_deg=rv.get("azim_deg"),
                        elev_deg=rv.get("elev_deg"),
                        camera_pos=rv.get("camera_pos"),
                        camera_target=rv.get("camera_target"),
                        width=max(64, min(2048, int(rv.get("width") or 960))),
                        height=max(64, min(2048, int(rv.get("height") or 720))),
                        part_ids=rv.get("part_ids"),
                        explode=float(rv.get("explode") or 0.0),
                        show_pins=bool(rv.get("show_pins", False)),
                        show_grid=bool(rv.get("show_grid", True)),
                    )
                    if not data_bytes:
                        raise ValueError("failed to render 3D view for attachment")
                elif body.get("content_b64") is not None:
                    data_bytes = base64.b64decode(str(body["content_b64"]))
                elif body.get("source_path"):
                    sp = _validate_hub_path(hub, body["source_path"], purpose="read", remote=self._is_remote_request())
                    if os.path.getsize(sp) > 48 * 1024 * 1024:
                        raise ValueError("attachment exceeds 48 MB limit")
                    with open(sp, "rb") as fh:
                        data_bytes = fh.read()
                elif body.get("text") is not None:
                    data_bytes = str(body["text"]).encode("utf-8")
                else:
                    raise ValueError("provide text, content_b64, source_path, or render_view")
                self._send_json(200, hub.put_project_aux(rel_path, data_bytes, project_id=body.get("project_id")))
                return
            if p == "/api/fs/favorites":
                body = self._read_json()
                self._send_json(200, hub.fs_add_favorite(body.get("path"), label=body.get("label"), remote=self._is_remote_request()))
                return
            if p == "/api/plates/select":
                body = self._read_json()
                st = hub.select_plate(
                    body.get("plate_id"),
                    project_id=body.get("project_id"),
                    world=body.get("world"),
                    plate_view=body.get("plate_view"),
                )
                self._send_json(200, {"ok": True, "state": st})
                return
            if p == "/api/plates/transform":
                self._send_json(200, hub.plate_edit("transform", self._read_json()))
                return
            if p == "/api/assembly/transform":
                self._send_json(200, hub.assembly_edit("transform", self._read_json()))
                return
            if p == "/api/assembly/hidden-subregions":
                self._send_json(200, hub.assembly_edit("hidden_subregions", self._read_json()))
                return
            if p == "/api/assembly/groups":
                self._send_json(200, hub.assembly_edit("groups", self._read_json()))
                return
            if p == "/api/assembly/mate":
                self._send_json(200, hub.assembly_mate(self._read_json()))
                return
            if p == "/api/plates/settings":
                body = self._read_json()
                if isinstance(body, dict) and body.get("dry_run"):
                    raise ValueError("dry_run is not supported for /api/plates/settings")
                self._send_json(200, hub.update_slicer_settings(body))
                return
            if p == "/api/slicer/preset":
                body = self._read_json()
                if isinstance(body, dict) and body.get("dry_run"):
                    raise ValueError("dry_run is not supported for /api/slicer/preset")
                self._send_json(200, hub.apply_slicer_preset(body))
                return
            if p == "/api/slicer/engine":
                body = self._read_json()
                if isinstance(body, dict) and body.get("dry_run"):
                    raise ValueError("dry_run is not supported for /api/slicer/engine")
                self._send_json(200, hub.set_slicer_engine((body or {}).get("engine_id") or (body or {}).get("slicer_engine")))
                return
            if p == "/api/slicer/engines":
                if not self._require_direct_loopback():
                    return
                body = self._read_json()
                if isinstance(body, dict) and body.get("dry_run"):
                    raise ValueError("dry_run is not supported for /api/slicer/engines")
                self._send_json(200, hub.add_slicer_engine(body))
                return
            if p == "/api/plates/duplicate":
                self._send_json(200, hub.plate_edit("duplicate", self._read_json()))
                return
            if p == "/api/plates/move-parts":
                self._send_json(200, hub.plate_edit("move_parts", self._read_json()))
                return
            if p == "/api/plates/parts/visibility":
                self._send_json(200, hub.plate_edit("visibility", self._read_json()))
                return
            if p == "/api/plates/parts/color":
                body = self._read_json()
                if isinstance(body, dict) and body.get("dry_run"):
                    raise ValueError("dry_run is not supported for /api/plates/parts/color")
                self._send_json(200, hub.set_parts_color(body))
                return
            if p == "/api/plates/parts/delete":
                self._send_json(200, hub.plate_edit("delete_parts", self._read_json()))
                return
            if p == "/api/plates/create":
                self._send_json(200, hub.plate_edit("create_plate", self._read_json()))
                return
            if p == "/api/plates/delete-bulk":
                body = self._read_json()
                if isinstance(body, dict) and body.get("dry_run"):
                    raise ValueError("dry_run is not supported for /api/plates/delete-bulk")
                self._send_json(200, hub.remove_plates(body.get("plate_ids") or []))
                return
            if p == "/api/plates/merge":
                self._send_json(200, hub.plate_edit("merge", self._read_json()))
                return
            if p == "/api/plates/consolidate":
                self._send_json(200, hub.plate_edit("consolidate", self._read_json()))
                return
            if p == "/api/plates/autofix":
                self._send_json(200, hub.plate_edit("autofix", self._read_json()))
                return
            if p == "/api/plates/bed-type":
                self._send_json(200, hub.plate_edit("bed_type", self._read_json()))
                return
            if p == "/api/plates/prime-tower":
                self._send_json(200, hub.plate_edit("prime_tower", self._read_json()))
                return
            if p == "/api/plates/undo":
                self._send_json(200, hub.plate_edit("undo", self._read_json()))
                return
            if p == "/api/plates/redo":
                self._send_json(200, hub.plate_edit("redo", self._read_json()))
                return
            if p == "/api/plates/flush":
                body = self._read_json()
                try:
                    self._send_json(200, hub.flush_plate(body.get("plate_id")))
                except Exception as exc:
                    st = hub.snapshot_state()
                    self._send_json(500, {"ok": False, "error": str(exc), "save_status": st.get("save_status"), "state": st})
                return
            if p == "/api/slice/run":
                body = self._read_json()
                if isinstance(body, dict) and body.get("dry_run"):
                    raise ValueError("dry_run is not supported for /api/slice/run")
                self._send_json(200, hub.start_background_slice(body))
                return
            if p == "/api/slice/cancel":
                body = self._read_json()
                self._send_json(200, hub.orchestrator.cancel_slice(
                    plate_id=body.get("plate_id"),
                    cancel_all=bool(body.get("all", False)),
                ))
                return
            if p == "/api/slice/prioritize":
                body = self._read_json()
                self._send_json(200, hub.orchestrator.prioritize_slice(body.get("plate_id")))
                return
            if p == "/api/print/start":
                body = self._read_json()
                is_rem = self._is_remote_request()
                fn = hub.start_print_job
                try:
                    fn_params = inspect.signature(fn).parameters
                except (TypeError, ValueError):
                    fn_params = {}
                res = fn(body, remote=is_rem) if "remote" in fn_params else fn(body)
                if is_rem and isinstance(res, dict) and isinstance(res.get("job"), dict):
                    res = dict(res)
                    res["job"] = _sanitize_job_for_caller(res["job"], remote=True)
                self._send_json(200, res)
                return
            if p == "/api/print/cancel":
                body = self._read_json()
                self._send_json(200, hub.orchestrator.cancel_print(body.get("printer_id")))
                return
            if p == "/api/print/dismiss":
                body = self._read_json()
                self._send_json(200, hub.orchestrator.dismiss_job(body.get("printer_id")))
                return
            if p == "/api/print/manual-pick":
                body = self._read_json()
                if (
                    body.get("model_idx") is None
                    and not body.get("slot_key")
                    and body.get("filament_id") is None
                ):
                    self._send_json(400, {"ok": False, "error": "model_idx, slot_key, or filament_id is required"})
                    return
                ctx = hub.set_manual_ams_pick(
                    plate_id=body.get("plate_id"),
                    model_idx=body.get("model_idx"),
                    slot=body["slot"],
                    printer_id=body.get("printer_id"),
                    slot_key=body.get("slot_key"),
                    filament_id=body.get("filament_id"),
                )
                self._send_json(200, ctx)
                return
            if p == "/api/printers":
                if not self._require_direct_loopback():
                    return
                body = self._read_json()
                if isinstance(body, dict) and body.get("dry_run"):
                    raise ValueError("dry_run is not supported for /api/printers")
                if isinstance(body, dict):
                    body = dict(body)
                    body["shared_fs"] = False
                res = hub.add_printer(body)
                self._send_json(201, res)
                return
            if p == "/api/printers/sync":
                if not self._require_direct_loopback():
                    return
                self._read_json()
                res = hub.sync_cloud_printers(force=True)
                self._send_json(200 if res.get("ok") else 503, res)
                return
            if p == "/api/printers/discover-lan":
                body = self._read_json()
                try:
                    t_s = max(0.5, min(5.0, float((body or {}).get("timeout", 3.0))))
                except (TypeError, ValueError):
                    t_s = 3.0
                self._send_json(200, hub.printer_mgr.discover_lan_printers(timeout_s=t_s))
                return
            if p.startswith("/api/printers/") and p.endswith("/wake"):
                self._read_json()
                pr_id = urllib.parse.unquote(p[len("/api/printers/"):-len("/wake")])
                self._send_json(200, hub.orchestrator.wake_printer(pr_id))
                return
            if p.startswith("/api/printers/") and p.endswith("/select"):
                pr_id = urllib.parse.unquote(p[len("/api/printers/"):-len("/select")])
                body = self._read_json()
                res = hub.select_printer(pr_id, wake_new=bool(body.get("wake", True)))
                self._send_json(200, res)
                return
            if p.startswith("/api/printers/") and p.endswith("/cycle-plug"):
                self._read_json()
                pr_id = urllib.parse.unquote(p[len("/api/printers/"):-len("/cycle-plug")])
                self._send_json(200, hub.orchestrator.cycle_plug(pr_id))
                return
            if p.startswith("/api/printers/") and p.endswith("/control"):
                pr_id = urllib.parse.unquote(p[len("/api/printers/"):-len("/control")])
                self._send_json(200, hub.control_printer(pr_id, self._read_json()))
                return
            if p.startswith("/api/printers/") and p.endswith("/auto-power"):
                pr_id = urllib.parse.unquote(p[len("/api/printers/"):-len("/auto-power")])
                try:
                    pr = hub.printer_mgr.get(pr_id)
                    pr_id = pr["id"]
                except KeyError as e:
                    self._send_json(404, {"ok": False, "error": str(e)})
                    return
                self._send_json(200, {"ok": True, "auto_power": hub.auto_power.configure(pr_id, self._read_json())})
                return
            if p.startswith("/api/printers/") and p.endswith("/calibration"):
                pr_id = urllib.parse.unquote(p[len("/api/printers/"):-len("/calibration")])
                body = self._read_json()
                try:
                    payload = hub.calib_store.configure(pr_id, body, strict=True)
                except KeyError as e:
                    self._send_json(404, {"ok": False, "error": str(e)})
                    return
                self._send_json(200, {"ok": True, **payload})
                return
            if p.startswith("/api/printers/") and p.endswith("/video/config"):
                pr_id = urllib.parse.unquote(p[len("/api/printers/"):-len("/video/config")])
                try:
                    pr = hub.printer_mgr.get(pr_id)
                    pr_id = pr["id"]
                except KeyError as e:
                    self._send_json(404, {"ok": False, "error": str(e)})
                    return
                body = self._read_json()
                self._send_json(200, {"ok": True, "video": hub.video_mgr.set_mode(pr_id, body.get("mode"))})
                return
            if p.startswith("/api/printers/") and p.endswith("/ams/override"):
                pr_id = urllib.parse.unquote(p[len("/api/printers/"):-len("/ams/override")])
                body = self._read_json()
                pr = hub.printer_mgr.get(pr_id)
                pid = pr["id"]
                busy_job_states = print_pipeline.NON_TERMINAL_STATES | {"printing"}
                job = hub.orchestrator.get_job(pid)
                if job and job.get("state") in busy_job_states:
                    raise printers.PrinterBusyError("AMS slots cannot be edited while a print job is active")
                has_plug = bool(
                    getattr(hub.printer_mgr, "has_smart_plug", printers.PrinterManager.has_smart_plug)(pr)
                )
                try:
                    st = hub.printer_mgr.get_status(pr, include_plug=has_plug)
                except Exception as e:
                    raise printers.PrinterBusyError("AMS slots cannot be edited while printer status is unavailable: %s" % e)
                if st.get("busy") or str(st.get("state") or "").upper() in printers.BUSY_STATES:
                    raise printers.PrinterBusyError("AMS slots cannot be edited while printing")
                if (
                    not st.get("connected")
                    and st.get("gateway_error")
                    and str(st.get("plug_state") or "").upper() != "OFF"
                ):
                    raise printers.PrinterBusyError(
                        "AMS slots cannot be edited while printer status is unavailable: %s" % st.get("gateway_error")
                    )
                job_after = hub.orchestrator.get_job(pid)
                if job_after and job_after.get("state") in busy_job_states:
                    raise printers.PrinterBusyError("AMS slots cannot be edited while a print job is active")
                slot = body["slot"]
                ov = filaments.save_ams_override(pid, slot, {
                    "profile_id": body.get("profile_id"),
                    "profile_name": body.get("profile_name"),
                    "material": body.get("material"),
                    "color_hex": body.get("color_hex"),
                    "name": body.get("name"),
                })
                sync_res = None
                if body.get("sync_printer") and not body.get("is_rfid"):
                    sync_res = hub.printer_mgr.ams_set_best_effort(
                        pr, slot, color_hex=body.get("color_hex"), preset=body.get("profile_name")
                    )
                self._send_json(200, {"ok": True, "override": ov, "sync": sync_res})
                return
            if p == "/api/upload":
                raw_name = urllib.parse.unquote(self.headers.get("X-Filename") or "dropped.3mf")
                safe_name = os.path.basename(raw_name.replace("\\", "/")).strip() or "dropped.3mf"
                ext = os.path.splitext(safe_name)[1].lower()
                if ext not in (".3mf", ".stl", ".obj", ".glb", ".gltf"):
                    self._send_json(400, {"ok": False, "error": "unsupported file type: %s" % (ext or safe_name)})
                    return
                data = self._read_body(max_bytes=self.MAX_UPLOAD_BODY_BYTES)
                if not data:
                    self._send_json(400, {"ok": False, "error": "empty upload"})
                    return
                up_root = platform_paths.bambuild_state_dir()
                up_dir = os.path.join(up_root, "uploads", uuid.uuid4().hex[:12])
                os.makedirs(up_dir, exist_ok=True)
                dest = os.path.join(up_dir, safe_name)
                tmp_dest = "%s.tmp.%s" % (dest, uuid.uuid4().hex[:8])
                try:
                    with open(tmp_dest, "wb") as f:
                        f.write(data)
                    if ext == ".3mf":
                        threemf.validate_3mf_zip(tmp_dest)
                    platform_paths.atomic_replace(tmp_dest, dest)
                except Exception:
                    try:
                        if os.path.exists(tmp_dest):
                            os.remove(tmp_dest)
                    except OSError:
                        pass
                    try:
                        os.rmdir(up_dir)
                    except OSError:
                        pass
                    raise
                req_world = (self.headers.get("X-World") or "").strip().lower() or None
                raw_ap_hdr = self.headers.get("X-Append-Plate")
                if raw_ap_hdr is None or not str(raw_ap_hdr).strip():
                    append_pl = None
                else:
                    append_pl = str(raw_ap_hdr).strip().lower() in ("1", "true", "yes")
                st = hub.open_file(dest, world=req_world, append_plate=append_pl)
                self._send_json(200, {"ok": True, "state": st})
                return
            if p == "/api/state":
                body = self._read_json()
                src = body.pop("source", "agent")
                st = hub.update_state(body, source=src)
                self._send_json(200, {"ok": True, "state": st})
                return
            if p == "/api/focus":
                body = self._read_json()
                st = hub.focus_view(body)
                self._send_json(200, {"ok": True, "state": st})
                return
            if p == "/api/pins":
                body = self._read_json()
                pin = hub.add_pin(body)
                self._send_json(200, {"ok": True, "pin": pin, "state": hub.snapshot_state()})
                return
            if p.startswith("/api/pins/") and p.endswith("/comments"):
                pid = urllib.parse.unquote(p[len("/api/pins/"):-len("/comments")])
                body = self._read_json()
                comment, pin, st = hub.add_pin_comment(pid, body.get("text"), author=body.get("author") or "agent")
                if pin is None:
                    self._send_json(404, {"ok": False, "error": "pin not found"})
                    return
                self._send_json(200, {"ok": True, "comment": comment, "pin": pin, "state": st})
                return
            if p.startswith("/api/pins/"):
                pid = urllib.parse.unquote(p.rsplit("/", 1)[-1])
                body = self._read_json()
                pin, st = hub.update_pin(pid, body)
                if pin is None:
                    self._send_json(404, {"ok": False, "error": "pin not found"})
                    return
                self._send_json(200, {"ok": True, "pin": pin, "state": st})
                return
            if p == "/api/snapshot":
                cid = self.headers.get("X-Capture-Id") or (qs.get("id", [""])[0])
                png = self._read_body()
                hub.submit_snapshot(cid, png)
                self._send_json(200, {"ok": True, "bytes": len(png)})
                return
            if p == "/api/see":
                body = self._read_json()
                out_path = body.get("out_path")
                ap = _validate_hub_path(hub, out_path, purpose="write", remote=self._is_remote_request()) if out_path else None
                timeout_s = float(body.get("timeout_s") or 4.0)
                png, st, src = hub.request_live_capture(timeout_s=timeout_s)
                if png is None:
                    self._send_json(409, {"ok": False, "error": "no browser tab connected and no slice loaded for fallback",
                                          "source": src, "state": st})
                    return
                if ap:
                    os.makedirs(os.path.dirname(ap) or ".", exist_ok=True)
                    with open(ap, "wb") as f:
                        f.write(png)
                    self._send_json(200, {"ok": True, "image": ap, "bytes": len(png), "source": src, "state": st})
                else:
                    self._send_json(200, {
                        "ok": True,
                        "png_b64": base64.b64encode(png).decode("ascii"),
                        "bytes": len(png),
                        "source": src,
                        "state": st,
                    })
                return
            if p == "/api/filaments/spools":
                body = self._read_json()
                action = body.get("action") or "toggle"
                spool = body.get("spool") or {}
                saved_path, updated_spools = filaments.update_my_spools(action, spool)
                self._send_json(200, {"ok": True, "path": saved_path, "my_spools": updated_spools})
                return
            if p == "/api/export/palette":
                body = self._read_json()
                raw_out_json = body.get("out_json") or body.get("out_path")
                is_rem = self._is_remote_request()
                jp = _validate_hub_path(hub, raw_out_json, purpose="write", remote=is_rem) if raw_out_json else None
                m3p = _validate_hub_path(hub, body["out_3mf"], purpose="write", remote=is_rem) if body.get("out_3mf") else None
                st = hub.snapshot_state()
                pal = st["palette"]
                res = {"ok": True, "palette": pal}
                if jp:
                    os.makedirs(os.path.dirname(jp) or ".", exist_ok=True)
                    with open(jp, "w", encoding="utf-8") as f:
                        json.dump({"file": st["file"], "palette": pal}, f, indent=2)
                        f.write("\n")
                    res["out_json"] = jp
                if m3p:
                    if not st["file"] or not st["file"].lower().endswith(".3mf"):
                        self._send_json(400, {"ok": False, "error": "active file is not a .3mf"})
                        return
                    res["export_3mf"] = assembly.export_recolored_3mf(st["file"], pal, m3p)
                self._send_json(200, res)
                return
            self._send_json(404, {"ok": False, "error": "unknown endpoint"})
        except _PayloadTooLargeError as e:
            self._send_json(413, {"ok": False, "error": str(e)})
        except HostPathDeniedError as e:
            self._send_json(403, {"ok": False, "error": str(e)})
        except printers.PrinterBusyError as e:
            self._send_json(409, {"ok": False, "error": str(e)})
        except (FileNotFoundError, ValueError, KeyError) as e:
            self._send_json(400, {"ok": False, "error": str(e)})
        except Exception as e:  # noqa: BLE001
            self._send_json(500, {"ok": False, "error": str(e)})
        finally:
            self._drain_unread_body()

    def do_PUT(self):
        self._body_read = False
        try:
            if not self._check_host():
                return
            if not self._check_origin():
                return
            self._send_json(405, {"ok": False, "error": "method not allowed"})
        finally:
            self._drain_unread_body()

    def do_DELETE(self):
        hub = self._hub()
        self._body_read = False
        try:
            if not self._check_host():
                return
            if not self._check_origin():
                return
            u = urllib.parse.urlsplit(self.path)
            if u.path == "/api/fs/favorites":
                body = self._read_json()
                self._send_json(200, hub.fs_remove_favorite(body.get("path")))
                return
            if u.path == "/api/projects/recent":
                body = self._read_json()
                self._send_json(200, hub.remove_recent_project(body.get("path")))
                return
            if u.path.startswith("/api/slicer/engines/"):
                if not self._require_direct_loopback():
                    return
                eng_id = urllib.parse.unquote(u.path[len("/api/slicer/engines/"):]).strip()
                self._send_json(200, hub.remove_slicer_engine(eng_id))
                return
            if u.path == "/api/project/aux":
                body = self._read_json()
                self._send_json(200, hub.delete_project_aux(body.get("path"), project_id=body.get("project_id")))
                return
            if u.path.startswith("/api/printers/"):
                if not self._require_direct_loopback():
                    return
                pr_id = urllib.parse.unquote(u.path[len("/api/printers/"):])
                if not pr_id or "/" in pr_id:
                    self._send_json(404, {"ok": False, "error": "unknown endpoint"})
                    return
                try:
                    self._send_json(200, hub.remove_printer(pr_id))
                except printers.PrinterBusyError as e:
                    self._send_json(409, {"ok": False, "error": str(e)})
                except KeyError as e:
                    self._send_json(404, {"ok": False, "error": str(e)})
                return
            if u.path.startswith("/api/pins/"):
                pid = urllib.parse.unquote(u.path.rsplit("/", 1)[-1])
                st = hub.delete_pin(pid)
                self._send_json(200, {"ok": True, "state": st})
                return
            if u.path.startswith("/api/plates/"):
                pl_id = urllib.parse.unquote(u.path.rsplit("/", 1)[-1])
                st = hub.remove_plate(pl_id)
                self._send_json(200, {"ok": True, "state": st})
                return
            self._send_json(404, {"ok": False, "error": "unknown endpoint"})
        except _PayloadTooLargeError as e:
            self._send_json(413, {"ok": False, "error": str(e)})
        except HostPathDeniedError as e:
            self._send_json(403, {"ok": False, "error": str(e)})
        except printers.PrinterBusyError as e:
            self._send_json(409, {"ok": False, "error": str(e)})
        except (FileNotFoundError, ValueError, KeyError) as e:
            self._send_json(400, {"ok": False, "error": str(e)})
        finally:
            self._drain_unread_body()


def make_handler(hub=None, web_dir=None, hub_getter=None, web_dir_getter=None):
    """Create a Handler subclass bound to a WorkspaceHub (or dynamic hub getter)."""
    class BoundHandler(Handler):
        pass

    BoundHandler.hub = hub
    BoundHandler.web_dir = web_dir
    BoundHandler._hub_getter = staticmethod(hub_getter) if hub_getter is not None else None
    BoundHandler._web_dir_getter = staticmethod(web_dir_getter) if web_dir_getter is not None else None
    return BoundHandler
