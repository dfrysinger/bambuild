"""HTTP request handler and route dispatch for BamBuild workspace server.

Decoupled from `workspace.server` via explicit hub injection (`make_handler(hub)`
or `Handler` subclass binding `hub` / `_hub_getter`).
"""
import base64
import gzip
import inspect
import ipaddress
import json
import mimetypes
import os
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
import weakref
from http.server import BaseHTTPRequestHandler

from bambu_core import platform_paths
from cloud import bambu_cloud
from workspace import assembly, filaments, print_pipeline, printers, slicer_catalog, threemf

DEFAULT_WEB_DIR = os.path.join(os.path.dirname(os.path.realpath(__file__)), "web")
_FFMPEG_INSTALL_LOCK = threading.Lock()
_FIREWALL_LOCK = threading.Lock()
WINDOWS_FIREWALL_RULE_NAME = "BamBuild Local Server"
_CLOUD_PENDING_TTL_S = 600.0
_CLOUD_PENDING_LOCK = threading.Lock()
_CLOUD_PENDING_BY_HUB = weakref.WeakKeyDictionary()


def _get_pending_cloud_login(hub):
    """Return non-expired in-memory pending Bambu Cloud verification state for `hub`, or None."""
    with _CLOUD_PENDING_LOCK:
        st = _CLOUD_PENDING_BY_HUB.get(hub)
        if not isinstance(st, dict):
            return None
        if time.monotonic() >= float(st.get("expires_at") or 0.0):
            _CLOUD_PENDING_BY_HUB.pop(hub, None)
            return None
        return dict(st)


def _set_pending_cloud_login(hub, email, verification_type, tfa_key=None):
    """Hold pending 2FA/email verification metadata strictly in RAM with TTL (never written to disk)."""
    with _CLOUD_PENDING_LOCK:
        _CLOUD_PENDING_BY_HUB[hub] = {
            "email": str(email or "").strip(),
            "verification_type": str(verification_type or "email_code").strip().lower(),
            "tfa_key": tfa_key,
            "expires_at": time.monotonic() + _CLOUD_PENDING_TTL_S,
        }


def _clear_pending_cloud_login(hub):
    with _CLOUD_PENDING_LOCK:
        _CLOUD_PENDING_BY_HUB.pop(hub, None)
_LAN_HOSTS_CACHE_LOCK = threading.Lock()
_LAN_HOSTS_CACHE = {"ts": 0.0, "fn_id": 0, "hosts": frozenset()}
_LAN_HOSTS_TTL_S = 15.0


def _canonicalize_host_token(raw):
    """Normalize a hostname or IP literal (stripping IPv6 brackets and %zone)."""
    s = str(raw or "").strip().lower()
    if not s:
        return None
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1].strip()
    if "%" in s:
        s = s.split("%", 1)[0].strip()
    if not s:
        return None
    if ":" in s:
        try:
            return str(ipaddress.IPv6Address(s))
        except ValueError:
            return None
    return s


def _parse_host_header(raw_host):
    """Parse an HTTP Host header into a normalized hostname (without port), or None if malformed."""
    if not raw_host:
        return None
    s = str(raw_host).strip()
    if not s or any(ch in s for ch in ("/", "\\", "?", "#", "@", " ", "\t", "\r", "\n")):
        return None
    try:
        parsed = urllib.parse.urlsplit("//" + s)
        _ = parsed.port  # validate optional port syntax/range
        host = parsed.hostname
    except ValueError:
        return None
    return _canonicalize_host_token(host)


def _env_allowed_hosts():
    """Return set of explicitly allowlisted hostnames from comma-separated BAM_ALLOWED_HOSTS."""
    raw = str(os.environ.get("BAM_ALLOWED_HOSTS") or "").strip()
    if not raw:
        return frozenset()
    out = set()
    for item in raw.split(","):
        tok = _canonicalize_host_token(item)
        if tok:
            out.add(tok)
    return frozenset(out)


def _detect_lan_ipv6s():
    """Return sorted local non-unspecified, non-multicast IPv6 addresses for Host allowlisting."""
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET6):
            raw = str(info[4][0] or "").split("%", 1)[0].strip()
            if not raw:
                continue
            try:
                addr = ipaddress.IPv6Address(raw)
            except ValueError:
                continue
            if addr.is_unspecified or addr.is_multicast:
                continue
            ips.add(str(addr))
    except OSError:
        pass
    return sorted(ips)


def _get_lan_allowed_hosts():
    """Return cached (15s TTL) set of LAN IPv4/IPv6 addresses and local hostnames for 0.0.0.0 mode."""
    now = time.monotonic()
    fn_id = id(_detect_lan_ipv4s)
    with _LAN_HOSTS_CACHE_LOCK:
        if (
            _LAN_HOSTS_CACHE["fn_id"] == fn_id
            and (now - _LAN_HOSTS_CACHE["ts"]) < _LAN_HOSTS_TTL_S
            and _LAN_HOSTS_CACHE["hosts"]
        ):
            return _LAN_HOSTS_CACHE["hosts"]
    hosts = set()
    for ip in _detect_lan_ipv4s():
        tok = _canonicalize_host_token(ip)
        if tok:
            hosts.add(tok)
    for ip6 in _detect_lan_ipv6s():
        tok = _canonicalize_host_token(ip6)
        if tok:
            hosts.add(tok)
    try:
        hn = (socket.gethostname() or "").strip().lower()
    except OSError:
        hn = ""
    if hn:
        hosts.add(hn)
        short = hn.split(".", 1)[0]
        if short:
            hosts.add(short)
            hosts.add(short + ".local")
        if not hn.endswith(".local"):
            hosts.add(hn + ".local")
    frozen = frozenset(hosts)
    with _LAN_HOSTS_CACHE_LOCK:
        _LAN_HOSTS_CACHE["ts"] = now
        _LAN_HOSTS_CACHE["fn_id"] = fn_id
        _LAN_HOSTS_CACHE["hosts"] = frozen
    return frozen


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


def _detect_lan_ipv4s():
    """Return sorted non-loopback, non-link-local IPv4 addresses for LAN URL display."""
    ips = set()
    # Primary outbound route interface check (no packets sent on UDP connect)
    for probe in (("192.0.2.1", 80), ("10.255.255.255", 1)):
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.2)
            s.connect(probe)
            ip = s.getsockname()[0]
            if ip:
                ips.add(ip)
        except OSError:
            pass
        finally:
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip:
                ips.add(ip)
    except OSError:
        pass
    out = []
    for raw in sorted(ips):
        try:
            addr = ipaddress.IPv4Address(raw)
        except ValueError:
            continue
        if addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_multicast:
            continue
        out.append(raw)
    return out


def _reveal_file_in_os(file_path):
    """Open the OS file manager highlighting `file_path` (non-blocking, shell=False)."""
    plat = str(sys.platform).lower()
    if plat == "darwin":
        subprocess.Popen(
            ["open", "-R", file_path],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    if plat.startswith("win"):
        subprocess.Popen(
            ["explorer.exe", "/select," + file_path],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **platform_paths.popen_detached_kwargs("win32"),
        )
        return True
    opener = shutil.which("xdg-open")
    if opener:
        subprocess.Popen(
            [opener, os.path.dirname(file_path) or "."],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **platform_paths.popen_detached_kwargs("linux"),
        )
        return True
    return False


def _add_windows_firewall_rule(program_path):
    """Trigger a one-time elevated `netsh advfirewall` allow rule for `program_path` on Private networks.

    Uses full `%SystemRoot%\\System32` paths and `shell=False` (never unqualified executable lookup).
    """
    if not program_path or not str(program_path).strip():
        return False, "Python executable path is unavailable."
    prog = os.path.abspath(str(program_path))
    if any(ch in prog for ch in ('"', "'", "`", "$", "\r", "\n", ";", "|", "&")):
        return False, "Refusing to pass unexpected characters in executable path to netsh."
    sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
    ps_exe = os.path.join(sys_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    netsh_exe = os.path.join(sys_root, "System32", "netsh.exe")
    # Pass netsh arguments safely via Start-Process -Verb RunAs -Wait -PassThru and propagate ExitCode
    ps_cmd = (
        f"$p = Start-Process -FilePath '{netsh_exe}' -Verb RunAs -Wait -PassThru "
        f"-ArgumentList @('advfirewall','firewall','add','rule',"
        f"'name=\"{WINDOWS_FIREWALL_RULE_NAME}\"',"
        f"'dir=in','action=allow','program=\"{prog}\"','profile=private','enable=yes'); "
        f"exit $p.ExitCode"
    )
    try:
        proc = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except OSError as exc:
        return False, f"Could not invoke Windows PowerShell: {exc}"
    except subprocess.TimeoutExpired:
        return False, "Timed out waiting for Windows Administrator firewall prompt."
    if proc.returncode == 0:
        return True, f'Added Windows Defender Firewall rule "{WINDOWS_FIREWALL_RULE_NAME}" for Private networks.'
    detail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()[-500:]
    if detail:
        return False, f"Windows Firewall prompt failed or was canceled (exit {proc.returncode}): {detail}"
    return False, f"Windows Firewall prompt failed or was canceled (exit {proc.returncode})."


class _PayloadTooLargeError(Exception):
    """Raised when an HTTP request body exceeds the configured size limit."""


class HostPathDeniedError(ValueError):
    """Raised when an HTTP or hub path violates the host filesystem allow/deny policy."""


def _is_within_root(path_str, root_str, *, case_insensitive=False):
    if not root_str:
        return False
    p = path_str.casefold() if case_insensitive else path_str
    r = root_str.casefold() if case_insensitive else root_str
    try:
        return os.path.commonpath([r, p]) == r
    except ValueError:
        return False


def _safe_bambuild_subdirs(home):
    """Return the read/list-allowed subdirectories inside BamBuild state directories."""
    state_dirs = [os.path.realpath(os.path.join(home, ".bambuild"))]
    cfg_state = os.path.realpath(platform_paths.bambuild_state_dir())
    if cfg_state not in state_dirs:
        state_dirs.append(cfg_state)
    subdirs = []
    for sd in state_dirs:
        for sub in ("work", "uploads", "downloads", "handoff"):
            p = os.path.realpath(os.path.join(sd, sub))
            if p not in subdirs:
                subdirs.append(p)
    return state_dirs, subdirs


def validate_host_path(path, *, purpose="read", allowed_roots=None, remote=False, allowed_files=None):
    """Canonicalize and enforce fail-closed host path policy for HTTP filesystem routes."""
    if path is None or not str(path).strip():
        raise ValueError("path is required")
    if platform_paths.is_unc_or_device_path(path):
        raise HostPathDeniedError("UNC and device paths are denied")
    canon = os.path.realpath(os.path.abspath(os.path.expanduser(str(path).strip())))
    home = os.path.realpath(os.path.abspath(os.path.expanduser("~")))
    is_win = os.name == "nt" or str(sys.platform).lower().startswith("win")

    temp_roots = []
    for cand in (tempfile.gettempdir(), "/tmp", "/private/tmp"):
        if cand:
            rc = os.path.realpath(os.path.abspath(cand))
            if rc not in temp_roots:
                temp_roots.append(rc)

    denied_dirs = [
        os.path.realpath(os.path.join(home, ".ssh")),
        os.path.realpath(os.path.join(home, ".aws")),
        os.path.realpath(os.path.join(home, ".gnupg")),
        os.path.realpath(os.path.join(home, ".netrc")),
        os.path.realpath(os.path.join(home, ".git-credentials")),
        os.path.realpath(os.path.join(home, ".kube")),
        os.path.realpath(os.path.join(home, ".docker")),
        os.path.realpath(os.path.join(home, ".config", "bambu-printer")),
        os.path.realpath(os.path.join(home, ".config", "bambuild")),
        os.path.realpath(os.path.join(home, "Library", "Keychains")),
        "/etc",
        os.path.realpath("/etc"),
        "/private/etc",
        "/proc",
        os.path.realpath("/proc"),
        "/System",
        os.path.realpath("/System"),
        "/var/db",
        os.path.realpath("/var/db"),
        "/private/var/db",
        "/Library/Keychains",
        os.path.realpath("/Library/Keychains"),
    ]
    # Windows credential & system directories (enforced on win32 and simulated Windows env)
    appdata = str(os.environ.get("APPDATA") or "").strip()
    local_appdata = str(os.environ.get("LOCALAPPDATA") or "").strip()
    sys_root = str(os.environ.get("SystemRoot") or os.environ.get("WINDIR") or "").strip()
    if appdata:
        denied_dirs.append(os.path.realpath(os.path.join(appdata, "Microsoft", "Credentials")))
        denied_dirs.append(os.path.realpath(os.path.join(appdata, "Microsoft", "Protect")))
    if local_appdata:
        denied_dirs.append(os.path.realpath(os.path.join(local_appdata, "Microsoft")))
    if sys_root:
        denied_dirs.append(os.path.realpath(sys_root))
    if is_win:
        denied_dirs.append(os.path.realpath(r"C:\Windows"))
        denied_dirs.append(os.path.realpath(os.path.join(home, "AppData", "Roaming", "Microsoft", "Credentials")))
        denied_dirs.append(os.path.realpath(os.path.join(home, "AppData", "Local", "Microsoft")))

    for denied in denied_dirs:
        if _is_within_root(canon, denied, case_insensitive=True):
            raise HostPathDeniedError("access denied for sensitive path")

    # Deny configured secret-bearing BamBuild files even when overridden via env
    for env_cfg_key in (
        "BAM_PRINTERS_CONFIG",
        "BAMBUILD_SLICERS_FILE",
        "BAM_HA_CREDS",
        "BAM_SENSORS_CONFIG",
        "BAM_DESKTOP_SETTINGS",
    ):
        raw_cfg_p = str(os.environ.get(env_cfg_key) or "").strip()
        if raw_cfg_p:
            cfg_real = os.path.realpath(os.path.abspath(os.path.expanduser(raw_cfg_p)))
            if _is_within_root(canon, cfg_real, case_insensitive=True):
                raise HostPathDeniedError("access denied for sensitive configuration file")

    # Inside ~/.bambuild (and BAM_STATE_DIR), allow read/list ONLY for project working/upload/download/handoff subdirs
    # (blocking printers.json, desktop_settings.json, server.lock, ams_cache.json, workspace_session.json, etc.)
    state_dirs, safe_bambuild_subdirs = _safe_bambuild_subdirs(home)
    if any(_is_within_root(canon, sd, case_insensitive=True) for sd in state_dirs):
        if purpose == "write":
            raise HostPathDeniedError("write access denied for protected configuration path")
        if not any(_is_within_root(canon, sub, case_insensitive=True) for sub in safe_bambuild_subdirs):
            raise HostPathDeniedError("access denied for sensitive BamBuild state path")

    base_l = os.path.basename(canon).casefold()
    if base_l == ".env" or base_l.startswith(".env."):
        raise HostPathDeniedError("access denied for sensitive file")
    cfg_root = os.path.realpath(os.path.join(home, ".config"))
    if _is_within_root(canon, cfg_root, case_insensitive=True):
        if ("token" in base_l and base_l.endswith(".json")) or "secret" in base_l:
            raise HostPathDeniedError("access denied for sensitive credential file")
    if purpose == "write":
        # Block writes to persistence/config/shell dotfiles in $HOME even when $HOME is under /tmp
        write_denied_dirs = [
            os.path.realpath(os.path.join(home, "Library", "LaunchAgents")),
            os.path.realpath(os.path.join(home, ".bambuild")),
            os.path.realpath(os.path.join(home, ".config")),
        ]
        for sd in state_dirs:
            if sd not in write_denied_dirs:
                write_denied_dirs.append(sd)
        if appdata:
            write_denied_dirs.append(
                os.path.realpath(os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup"))
            )
        for wd in write_denied_dirs:
            if _is_within_root(canon, wd, case_insensitive=True):
                raise HostPathDeniedError("write access denied for protected configuration path")
        if os.path.dirname(canon).casefold() == home.casefold() and base_l.startswith("."):
            raise HostPathDeniedError("write access denied for home dotfile")

    if remote:
        # Remote callers (non-loopback peers or proxied requests) are strictly bounded to
        # safe BamBuild subdirs, explicit BAM_ALLOWED_ROOTS, and loaded project scope (never $HOME).
        roots = list(safe_bambuild_subdirs)
    else:
        roots = [home] + list(temp_roots)

    env_roots = os.environ.get("BAM_ALLOWED_ROOTS") or ""
    for raw_r in env_roots.split(os.pathsep):
        raw_r = raw_r.strip()
        if raw_r:
            roots.append(os.path.realpath(os.path.abspath(os.path.expanduser(raw_r))))
    for extra in (allowed_roots or ()):
        if extra:
            roots.append(os.path.realpath(os.path.abspath(os.path.expanduser(str(extra)))))

    if any(_is_within_root(canon, r, case_insensitive=is_win) for r in roots):
        return canon

    if remote and purpose != "write" and allowed_files:
        for af in allowed_files:
            if not af:
                continue
            af_real = os.path.realpath(os.path.abspath(os.path.expanduser(str(af))))
            if (canon.casefold() == af_real.casefold()) if is_win else (canon == af_real):
                return canon

    raise HostPathDeniedError("path outside allowed roots")


def _validate_hub_path(hub, path, purpose="read", remote=False):
    fn = getattr(hub, "validate_host_path", None)
    if callable(fn):
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        if "remote" in params:
            return fn(path, purpose=purpose, remote=remote)
        return fn(path, purpose=purpose)
    return validate_host_path(path, purpose=purpose, remote=remote)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    MAX_JSON_BODY_BYTES = 16 * 1024 * 1024
    MAX_UPLOAD_BODY_BYTES = 256 * 1024 * 1024
    _LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
    _LOOPBACK_PEERS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})
    _PROXY_HEADERS = (
        "X-Forwarded-For",
        "X-Forwarded-Host",
        "X-Forwarded-Proto",
        "X-Forwarded-Port",
        "Forwarded",
    )

    hub = None
    web_dir = None
    _hub_getter = None
    _web_dir_getter = None

    def _peer_ip(self):
        addr = getattr(self, "client_address", None)
        if isinstance(addr, (tuple, list)) and addr:
            return str(addr[0] or "").split("%", 1)[0].strip().lower()
        return ""

    def _is_remote_request(self):
        """Return True if the request came from a non-loopback peer, through a reverse proxy, or with a non-loopback Host."""
        peer = self._peer_ip()
        if peer not in self._LOOPBACK_PEERS:
            return True
        for hdr in self._PROXY_HEADERS:
            if (self.headers.get(hdr) or "").strip():
                return True
        raw_host = (self.headers.get("Host") or "").strip()
        if raw_host:
            host_name = _parse_host_header(raw_host)
            if not host_name or host_name not in self._LOOPBACK_HOSTS:
                return True
        return False

    def _is_direct_loopback(self):
        """Return True iff peer is loopback, no proxy headers exist, and Host header is loopback."""
        if self._is_remote_request():
            return False
        raw_host = (self.headers.get("Host") or "").strip()
        if not raw_host:
            return False
        host_name = _parse_host_header(raw_host)
        return bool(host_name and host_name in self._LOOPBACK_HOSTS)

    def _require_direct_loopback(self):
        """Enforce direct localhost access: loopback peer, no proxy headers, and loopback Host header."""
        if not self._is_direct_loopback():
            self._send_json(403, {"ok": False, "error": "direct localhost access required"})
            return False
        return True

    def _check_host(self, *, head_only=False):
        """Enforce Host header allowlist on every request to block DNS rebinding attacks."""
        def _deny():
            if head_only:
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self._send_json(403, {"ok": False, "error": "forbidden host"})
            return False

        raw_host = (self.headers.get("Host") or "").strip()
        if not raw_host:
            if str(getattr(self, "request_version", "HTTP/1.1")).upper() == "HTTP/1.0":
                return True
            return _deny()

        host_name = _parse_host_header(raw_host)
        if not host_name:
            return _deny()
        if host_name in self._LOOPBACK_HOSTS:
            return True
        if host_name in _env_allowed_hosts():
            return True
        try:
            hub = self._hub()
            bind_host = getattr(hub, "bind_host", "127.0.0.1")
        except RuntimeError:
            bind_host = "127.0.0.1"
        if bind_host == "0.0.0.0" and host_name in _get_lan_allowed_hosts():
            return True
        return _deny()

    def _check_origin(self):
        """Reject cross-site and cross-origin (scheme/host/port) requests while keeping same-origin, loopback, and CLI calls working."""
        sec_site = str(self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_site == "cross-site":
            self._send_json(403, {"ok": False, "error": "forbidden cross-site request"})
            return False

        origin = self.headers.get("Origin")
        if origin is None or not str(origin).strip():
            return True
        raw_origin = str(origin).strip()
        if raw_origin.lower() == "null":
            self._send_json(403, {"ok": False, "error": "forbidden origin"})
            return False
        try:
            parsed = urllib.parse.urlsplit(raw_origin)
            origin_scheme = (parsed.scheme or "").strip().lower()
            origin_host = (parsed.hostname or "").strip().lower()
            origin_port = parsed.port
        except ValueError:
            self._send_json(403, {"ok": False, "error": "forbidden origin"})
            return False
        if origin_scheme not in ("http", "https") or not origin_host:
            self._send_json(403, {"ok": False, "error": "forbidden origin"})
            return False
        origin_eff_port = origin_port if origin_port is not None else (443 if origin_scheme == "https" else 80)

        peer_is_loopback = self._peer_ip() in self._LOOPBACK_PEERS
        if peer_is_loopback:
            xfp = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
            if xfp and xfp not in ("http", "https"):
                self._send_json(403, {"ok": False, "error": "forbidden cross-origin request"})
                return False
            expected_scheme = xfp or "http"
        else:
            # Never honor spoofed X-Forwarded-Proto from non-loopback peers
            expected_scheme = "http"
        if origin_scheme != expected_scheme:
            self._send_json(403, {"ok": False, "error": "forbidden cross-origin request"})
            return False

        def _matches_target_host(raw_h):
            if not raw_h:
                return False
            try:
                hp = urllib.parse.urlsplit("//" + raw_h)
                req_host = (hp.hostname or "").strip().lower()
                req_port = hp.port
            except ValueError:
                return False
            if not req_host:
                return False
            host_ok = (origin_host == req_host) or (
                origin_host in self._LOOPBACK_HOSTS and req_host in self._LOOPBACK_HOSTS
            )
            if not host_ok:
                return False
            if req_port is not None:
                return origin_eff_port == req_port
            return origin_eff_port == (443 if expected_scheme == "https" else 80)

        raw_host = (self.headers.get("Host") or "").strip()
        if _matches_target_host(raw_host):
            return True

        # Allow reverse-proxy / Tailscale Serve forwarding when TCP peer & backend Host are loopback
        if raw_host and peer_is_loopback:
            base_host = _parse_host_header(raw_host) or ""
            if base_host in self._LOOPBACK_HOSTS:
                xfh = (self.headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
                if xfh and _matches_target_host(xfh):
                    return True

        self._send_json(403, {"ok": False, "error": "forbidden cross-origin request"})
        return False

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
        rel = rel_path.lstrip("/") or "index.html"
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
            })
            return
        if p == "/api/desktop/network":
            if not self._check_origin():
                return
            sec_site = str(self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_site == "cross-site":
                self._send_json(403, {"ok": False, "error": "forbidden cross-site request"})
                return
            cfg = platform_paths.load_desktop_settings()
            live_host = getattr(hub, "bind_host", cfg["bind_host"])
            live_port = int(getattr(hub, "bind_port", cfg["port"]) or platform_paths.DEFAULT_WORKSPACE_PORT)
            managed_by = getattr(hub, "managed_by", "external")
            direct_local = self._is_direct_loopback()
            lan_urls = (
                ["http://%s:%d" % (ip, live_port) for ip in _detect_lan_ipv4s()]
                if direct_local
                else []
            )
            self._send_json(200, {
                "ok": True,
                "bind_host": live_host,
                "configured_bind_host": cfg["bind_host"],
                "port": live_port,
                "lan_warning_acknowledged": bool(cfg["lan_warning_acknowledged"]),
                "managed_by": managed_by,
                "lan_urls": lan_urls,
                "local_url": "http://127.0.0.1:%d" % live_port,
                "tailscale_cmd": "tailscale serve --bg %d" % live_port,
                "can_edit": direct_local,
                "is_remote": not direct_local,
                "active_print_job": bool(hub.orchestrator.has_active_job()),
                "restart_required": bool(cfg["bind_host"] != live_host),
            })
            return
        if p == "/api/cloud/status":
            if not self._check_origin():
                return
            if not self._require_direct_loopback():
                return
            auth_st = bambu_cloud.cloud_auth_status()
            pending = _get_pending_cloud_login(hub)
            self._send_json(200, {
                "ok": True,
                "signed_in": bool(auth_st.get("signed_in")),
                "email": auth_st.get("email"),
                "has_token": bool(auth_st.get("has_token")),
                "pending_verification": pending is not None,
                "verification_type": pending.get("verification_type") if pending else None,
            })
            return
        if p == "/api/desktop/capabilities":
            if not self._check_origin():
                return
            sec_site = str(self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_site == "cross-site":
                self._send_json(403, {"ok": False, "error": "forbidden cross-site request"})
                return
            ff_path = platform_paths.find_ffmpeg()
            method, _argv = platform_paths.detect_ffmpeg_install_method()
            direct_local = self._is_direct_loopback()
            os_name = (
                "windows"
                if str(sys.platform).lower().startswith("win")
                else ("macos" if sys.platform == "darwin" else "linux")
            )
            self._send_json(200, {
                "ok": True,
                "os": os_name,
                "platform": sys.platform,
                "ffmpeg_installed": bool(ff_path),
                "ffmpeg_path": ff_path if direct_local else None,
                "install_method": method,
                "manual_hint": platform_paths.ffmpeg_manual_install_hint(),
                "can_install_ffmpeg": bool(direct_local and method in ("brew", "winget")),
                "is_remote": not direct_local,
            })
            return
        if p.startswith("/api/desktop/handoff/"):
            raw_seg = p[len("/api/desktop/handoff/"):]
            fname = urllib.parse.unquote(raw_seg)
            if (
                not raw_seg
                or not fname
                or "/" in raw_seg
                or "\\" in raw_seg
                or "/" in fname
                or "\\" in fname
                or ".." in fname
                or "\x00" in fname
                or os.path.basename(fname) != fname
                or platform_paths.is_unc_or_device_path(fname)
            ):
                self._send_json(403, {"ok": False, "error": "invalid handoff filename"})
                return
            if not fname.lower().endswith(".3mf"):
                self._send_json(400, {"ok": False, "error": "handoff file must end with .3mf"})
                return
            handoff_root = os.path.realpath(platform_paths.bambuild_handoff_dir())
            target_fp = os.path.realpath(os.path.join(handoff_root, fname))
            is_win = os.name == "nt" or str(sys.platform).lower().startswith("win")
            if not _is_within_root(target_fp, handoff_root, case_insensitive=is_win) or target_fp == handoff_root:
                self._send_json(403, {"ok": False, "error": "handoff file outside allowed directory"})
                return
            if not os.path.isfile(target_fp):
                self._send_json(404, {"ok": False, "error": "handoff file not found"})
                return
            with open(target_fp, "rb") as fh:
                blob = fh.read()
            safe_fn = fname.replace('"', "").replace("\r", "").replace("\n", "")
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", f'attachment; filename="{safe_fn}"')
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(blob)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(blob)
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
                _is_within_root(media_real, tr) and media_real != tr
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
                self._send_json(200, hub.get_printer_dashboard(pr_id))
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
            self._send_json(200, {"ok": True, "auto_power": hub.auto_power.get_state(pr_id)})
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
            items = hub.video_mgr.list_history(printer_id=pr_f, kind=kind_f, limit=lim)
            self._send_json(200, {
                "ok": True,
                "items": items,
                "printers": hub.printer_mgr.list_public(),
                "total": len(items),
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
                body = self._read_json()
                raw_host = str((body or {}).get("bind_host") or "").strip()
                if raw_host not in ("127.0.0.1", "0.0.0.0"):
                    self._send_json(400, {"ok": False, "error": "bind_host must be '127.0.0.1' or '0.0.0.0'"})
                    return
                ack = (body or {}).get("lan_warning_acknowledged") is True
                if raw_host == "0.0.0.0" and not ack:
                    self._send_json(400, {"ok": False, "error": "lan_warning_acknowledged must be true to enable LAN access"})
                    return
                cur_cfg = platform_paths.load_desktop_settings()
                raw_port = (body or {}).get("port")
                if raw_port is None:
                    port = int(getattr(hub, "bind_port", cur_cfg["port"]) or platform_paths.DEFAULT_WORKSPACE_PORT)
                else:
                    if isinstance(raw_port, bool) or not isinstance(raw_port, int):
                        self._send_json(400, {"ok": False, "error": "port must be an integer between 1024 and 65535"})
                        return
                    port = raw_port
                    if not (1024 <= port <= 65535):
                        self._send_json(400, {"ok": False, "error": "port must be between 1024 and 65535"})
                        return
                new_cfg = {
                    "bind_host": raw_host,
                    "port": port,
                    "lan_warning_acknowledged": ack if raw_host == "0.0.0.0" else bool(cur_cfg.get("lan_warning_acknowledged", False)),
                }
                managed_tauri = getattr(hub, "managed_by", "external") == "tauri"
                if managed_tauri:
                    if not hub.orchestrator.begin_restart_gate():
                        err_code = "print_job_active" if hub.orchestrator.has_active_job() else "server_restarting"
                        self._send_json(409, {"ok": False, "error": err_code})
                        return
                    try:
                        saved = platform_paths.save_desktop_settings(new_cfg)
                    except Exception:
                        hub.orchestrator.release_restart_gate()
                        raise
                    try:
                        self._send_json(200, {
                            "ok": True,
                            "restarting": True,
                            "managed_externally": False,
                            "restart_required": False,
                            "bind_host": saved["bind_host"],
                            "port": saved["port"],
                            "lan_warning_acknowledged": saved["lan_warning_acknowledged"],
                        })
                    finally:
                        req_restart = getattr(hub, "request_restart", None)
                        if callable(req_restart):
                            req_restart(exit_code=75)
                    return
                # Externally managed (e.g. launchd): write settings WITHOUT holding restart gate
                # so subsequent print admissions continue working until the service restarts.
                saved = platform_paths.save_desktop_settings(new_cfg)
                live_host = getattr(hub, "bind_host", "127.0.0.1")
                self._send_json(200, {
                    "ok": True,
                    "restarting": False,
                    "managed_externally": True,
                    "restart_required": bool(saved["bind_host"] != live_host),
                    "bind_host": saved["bind_host"],
                    "port": saved["port"],
                    "lan_warning_acknowledged": saved["lan_warning_acknowledged"],
                })
                return
            if p == "/api/cloud/login":
                if not self._require_direct_loopback():
                    return
                body = self._read_json()
                email = str((body or {}).get("email") or "").strip()
                password = str((body or {}).get("password") or "")
                if not email or not password:
                    self._send_json(400, {"ok": False, "error": "email and password are required"})
                    return
                res = bambu_cloud.start_login(email, password)
                password = None
                if not res.get("ok"):
                    _clear_pending_cloud_login(hub)
                    self._send_json(401, {"ok": False, "error": res.get("error") or "Bambu Cloud login failed"})
                    return
                if res.get("needs_verification"):
                    vtype = res.get("verification_type") or "email_code"
                    _set_pending_cloud_login(hub, email=email, verification_type=vtype, tfa_key=res.get("tfa_key"))
                    self._send_json(200, {
                        "ok": True,
                        "signed_in": False,
                        "needs_verification": True,
                        "verification_type": vtype,
                        "message": res.get("message") or "Verification code required.",
                    })
                    return
                _clear_pending_cloud_login(hub)
                hub.cloud_sync_enabled = True
                synced_count = 0
                try:
                    sync_res = hub.sync_cloud_printers(force=True)
                    synced_count = int((sync_res or {}).get("cloud_count") or 0)
                except Exception:
                    synced_count = 0
                self._send_json(200, {
                    "ok": True,
                    "signed_in": True,
                    "email": res.get("email") or email,
                    "synced_count": synced_count,
                    "printers": hub.printer_mgr.list_public(),
                })
                return
            if p == "/api/cloud/verify":
                if not self._require_direct_loopback():
                    return
                body = self._read_json()
                code = str((body or {}).get("code") or "").strip()
                if not code:
                    self._send_json(400, {"ok": False, "error": "verification code is required"})
                    return
                pending = _get_pending_cloud_login(hub)
                if pending is None:
                    self._send_json(400, {"ok": False, "error": "No pending verification session — please sign in again"})
                    return
                email = str(pending.get("email") or (body or {}).get("email") or "").strip()
                vtype = pending.get("verification_type") or "email_code"
                tfa_key = pending.get("tfa_key")
                res = bambu_cloud.complete_login_verification(
                    email,
                    code,
                    tfa_key=tfa_key,
                    verification_type=vtype,
                )
                code = None
                if not res.get("ok"):
                    self._send_json(401, {"ok": False, "error": res.get("error") or "Verification failed"})
                    return
                _clear_pending_cloud_login(hub)
                hub.cloud_sync_enabled = True
                synced_count = 0
                try:
                    sync_res = hub.sync_cloud_printers(force=True)
                    synced_count = int((sync_res or {}).get("cloud_count") or 0)
                except Exception:
                    synced_count = 0
                self._send_json(200, {
                    "ok": True,
                    "signed_in": True,
                    "email": res.get("email") or email,
                    "synced_count": synced_count,
                    "printers": hub.printer_mgr.list_public(),
                })
                return
            if p == "/api/cloud/logout":
                if not self._require_direct_loopback():
                    return
                self._read_json()
                _clear_pending_cloud_login(hub)
                bambu_cloud.logout()
                if hasattr(hub, "printer_mgr") and hasattr(hub.printer_mgr, "close_cloud_hub"):
                    hub.printer_mgr.close_cloud_hub()
                self._send_json(200, {"ok": True, "signed_in": False})
                return
            if p == "/api/desktop/install-ffmpeg":
                if not self._require_direct_loopback():
                    return
                self._read_json()
                method, argv = platform_paths.detect_ffmpeg_install_method()
                if method not in ("brew", "winget") or not argv:
                    self._send_json(400, {
                        "ok": False,
                        "error": "automatic_install_unavailable",
                        "install_method": method,
                        "manual_hint": platform_paths.ffmpeg_manual_install_hint(),
                    })
                    return
                if not _FFMPEG_INSTALL_LOCK.acquire(blocking=False):
                    self._send_json(409, {"ok": False, "error": "ffmpeg_install_in_progress"})
                    return
                try:
                    proc = subprocess.run(
                        list(argv),
                        shell=False,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=300,
                        **platform_paths.popen_hidden_kwargs(),
                    )
                    ff_path = platform_paths.find_ffmpeg()
                    if ff_path and hasattr(hub, "video_mgr"):
                        if hasattr(hub.video_mgr, "on_ffmpeg_installed"):
                            hub.video_mgr.on_ffmpeg_installed(ff_path)
                        else:
                            hub.video_mgr.ffmpeg = ff_path
                    ok = proc.returncode == 0 and bool(ff_path)
                    out_tail = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-1000:]
                    payload = {
                        "ok": ok,
                        "install_method": method,
                        "ffmpeg_installed": bool(ff_path),
                        "ffmpeg_path": ff_path,
                        "returncode": proc.returncode,
                        "output": out_tail,
                    }
                    if not ok:
                        if proc.returncode != 0:
                            payload["error"] = (
                                f"ffmpeg install failed (exit {proc.returncode}): {out_tail}"
                                if out_tail
                                else f"ffmpeg install failed (exit {proc.returncode})"
                            )
                        else:
                            payload["error"] = (
                                "ffmpeg install finished, but ffmpeg binary was not found on this system"
                            )
                    self._send_json(200 if ok else 500, payload)
                finally:
                    _FFMPEG_INSTALL_LOCK.release()
                return
            if p == "/api/desktop/firewall":
                if not self._require_direct_loopback():
                    return
                self._read_json()
                if not str(sys.platform).lower().startswith("win"):
                    self._send_json(400, {
                        "ok": False,
                        "error": "Windows Defender Firewall helper is only available on Windows.",
                    })
                    return
                if not _FIREWALL_LOCK.acquire(blocking=False):
                    self._send_json(409, {"ok": False, "error": "firewall_update_in_progress"})
                    return
                try:
                    ok, msg = _add_windows_firewall_rule(sys.executable)
                    if ok:
                        self._send_json(200, {
                            "ok": True,
                            "rule_name": WINDOWS_FIREWALL_RULE_NAME,
                            "program": sys.executable,
                            "message": msg or "Windows Defender Firewall rule added.",
                        })
                    else:
                        self._send_json(500, {
                            "ok": False,
                            "error": msg or "Failed to add Windows Defender Firewall rule.",
                        })
                finally:
                    _FIREWALL_LOCK.release()
                return
            if p == "/api/desktop/reveal-handoff":
                if not self._require_direct_loopback():
                    return
                body = self._read_json()
                raw_fp = str((body or {}).get("path") or "").strip()
                if not raw_fp:
                    self._send_json(400, {"ok": False, "error": "path is required"})
                    return
                if platform_paths.is_unc_or_device_path(raw_fp):
                    self._send_json(403, {"ok": False, "error": "UNC and device paths are denied"})
                    return
                handoff_root = os.path.realpath(platform_paths.bambuild_handoff_dir())
                target_fp = os.path.realpath(os.path.abspath(os.path.expanduser(raw_fp)))
                is_win = os.name == "nt" or str(sys.platform).lower().startswith("win")
                if not _is_within_root(target_fp, handoff_root, case_insensitive=is_win) or not os.path.isfile(target_fp):
                    self._send_json(403, {"ok": False, "error": "file must be inside ~/.bambuild/handoff"})
                    return
                opened = _reveal_file_in_os(target_fp)
                if not opened:
                    self._send_json(500, {
                        "ok": False,
                        "error": "Could not open file manager on this system",
                        "path": target_fp,
                    })
                    return
                self._send_json(200, {"ok": True, "path": target_fp})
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
                self._send_json(200, {"ok": True, "auto_power": hub.auto_power.configure(pr_id, self._read_json())})
                return
            if p.startswith("/api/printers/") and p.endswith("/video/config"):
                pr_id = urllib.parse.unquote(p[len("/api/printers/"):-len("/video/config")])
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
                spools = filaments.load_my_spools()
                sid = spool.get("id")
                if action == "remove":
                    spools = [s for s in spools if s["id"] != sid]
                elif action == "add":
                    spools = [s for s in spools if s["id"] != sid] + [spool]
                else:
                    if any(s["id"] == sid for s in spools):
                        spools = [s for s in spools if s["id"] != sid]
                    else:
                        spools.append(spool)
                saved_path = filaments.save_my_spools(spools)
                self._send_json(200, {"ok": True, "path": saved_path, "my_spools": filaments.load_my_spools()})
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
