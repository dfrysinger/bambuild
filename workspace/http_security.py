"""HTTP host/origin/loopback security and host-filesystem path policy for BamBuild.

Leaf module shared by `workspace.http_routes`, `workspace.desktop_routes`, and `workspace.server`.
Never imports `http_routes`, `desktop_routes`, or `server`.
"""
import inspect
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

from bambu_core import platform_paths

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
LOOPBACK_PEERS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})
PROXY_HEADERS = (
    "X-Forwarded-For",
    "X-Forwarded-Host",
    "X-Forwarded-Proto",
    "X-Forwarded-Port",
    "Forwarded",
)

_LAN_HOSTS_CACHE_LOCK = threading.Lock()
_LAN_HOSTS_CACHE = {"ts": 0.0, "fn_id": (0, 0), "hosts": frozenset()}
_LAN_HOSTS_TTL_S = 15.0

_TS_HOSTS_CACHE_LOCK = threading.Lock()
_TS_HOSTS_CACHE = {
    "ts": 0.0,
    "last_ok_ts": 0.0,
    "loaded": False,
    "hosts": frozenset(),
    "ttl": 60.0,
    "gen": 0,
    "refreshing": False,
    "refresh_event": None,
}
_TS_HOSTS_TTL_S = 60.0
_TS_HOSTS_FAIL_TTL_S = 3.0
_TS_HOSTS_STALE_GRACE_S = 300.0

_SETTINGS_HOSTS_CACHE_LOCK = threading.Lock()
_SETTINGS_HOSTS_CACHE = {"path": "", "sig": None, "hosts": frozenset()}


class HostPathDeniedError(ValueError):
    """Raised when an HTTP or hub path violates the host filesystem allow/deny policy."""


def is_within_root(path_str, root_str, *, case_insensitive=False):
    """Return True iff `path_str` is equal to or strictly inside `root_str`."""
    if not root_str:
        return False
    p = path_str.casefold() if case_insensitive else path_str
    r = root_str.casefold() if case_insensitive else root_str
    try:
        return os.path.commonpath([r, p]) == r
    except ValueError:
        return False


_is_within_root = is_within_root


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
    s = s.rstrip(".")
    return s or None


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


parse_host_header = _parse_host_header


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


env_allowed_hosts = _env_allowed_hosts


def _settings_allowed_hosts():
    """Return owner-persisted `allowed_hosts` from `desktop_settings.json` (stat-cached)."""
    p = platform_paths.desktop_settings_path()
    try:
        st = os.stat(p)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    with _SETTINGS_HOSTS_CACHE_LOCK:
        if _SETTINGS_HOSTS_CACHE["path"] == p and _SETTINGS_HOSTS_CACHE["sig"] == sig:
            return _SETTINGS_HOSTS_CACHE["hosts"]
    if sig is None:
        frozen = frozenset()
    else:
        raw_hosts = platform_paths.load_desktop_settings(p).get("allowed_hosts") or ()
        out = set()
        for item in raw_hosts:
            tok = _canonicalize_host_token(item)
            if tok:
                out.add(tok)
        frozen = frozenset(out)
    with _SETTINGS_HOSTS_CACHE_LOCK:
        _SETTINGS_HOSTS_CACHE["path"] = p
        _SETTINGS_HOSTS_CACHE["sig"] = sig
        _SETTINGS_HOSTS_CACHE["hosts"] = frozen
    return frozen


def _find_tailscale_bin():
    hit = shutil.which("tailscale")
    if hit:
        return hit
    if sys.platform == "darwin":
        mac_app = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
        if os.path.isfile(mac_app) and os.access(mac_app, os.X_OK):
            return mac_app
    return None


def _get_tailscale_allowed_hosts():
    """Return 60s-cached local Tailscale DNSName and TailscaleIPs for Tailscale Serve Host verification."""
    now = time.monotonic()
    wait_event = None
    with _TS_HOSTS_CACHE_LOCK:
        ttl = float(_TS_HOSTS_CACHE.get("ttl") or _TS_HOSTS_TTL_S)
        if _TS_HOSTS_CACHE["loaded"] and (now - _TS_HOSTS_CACHE["ts"]) < ttl:
            return _TS_HOSTS_CACHE["hosts"]
        prev_hosts = _TS_HOSTS_CACHE["hosts"]
        prev_last_ok_ts = float(_TS_HOSTS_CACHE.get("last_ok_ts") or 0.0)
        if _TS_HOSTS_CACHE.get("refreshing"):
            # Coalesce concurrent refreshes: return in-grace hosts immediately or wait for the in-flight probe
            if prev_hosts and prev_last_ok_ts > 0.0 and (now - prev_last_ok_ts) < _TS_HOSTS_STALE_GRACE_S:
                return prev_hosts
            wait_event = _TS_HOSTS_CACHE.get("refresh_event")
        else:
            _TS_HOSTS_CACHE["refreshing"] = True
            my_gen = int(_TS_HOSTS_CACHE.get("gen") or 0) + 1
            _TS_HOSTS_CACHE["gen"] = my_gen
            my_event = threading.Event()
            _TS_HOSTS_CACHE["refresh_event"] = my_event

    if wait_event is not None:
        signaled = wait_event.wait(timeout=3.5)
        with _TS_HOSTS_CACHE_LOCK:
            if signaled and _TS_HOSTS_CACHE["loaded"]:
                cur_hosts = _TS_HOSTS_CACHE["hosts"]
                cur_last_ok_ts = float(_TS_HOSTS_CACHE.get("last_ok_ts") or 0.0)
                if cur_hosts and cur_last_ok_ts > 0.0 and (time.monotonic() - cur_last_ok_ts) < _TS_HOSTS_STALE_GRACE_S:
                    return cur_hosts
            return frozenset()

    hosts = set()
    probe_ok = False
    bin_missing = False
    try:
        ts_bin = _find_tailscale_bin()
        if not ts_bin:
            bin_missing = True
        else:
            try:
                proc = subprocess.run(
                    [ts_bin, "status", "--json"],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    stdin=subprocess.DEVNULL,
                    **platform_paths.popen_hidden_kwargs(),
                )
                if proc.returncode == 0 and proc.stdout:
                    data = json.loads(proc.stdout)
                    if isinstance(data, dict):
                        probe_ok = True
                        self_info = data.get("Self")
                        if isinstance(self_info, dict):
                            dns_name = _canonicalize_host_token(self_info.get("DNSName"))
                            if dns_name:
                                hosts.add(dns_name)
                            for ip in (self_info.get("TailscaleIPs") or ()):
                                tok = _canonicalize_host_token(ip)
                                if tok:
                                    hosts.add(tok)
                        for ip in (data.get("TailscaleIPs") or ()):
                            tok = _canonicalize_host_token(ip)
                            if tok:
                                hosts.add(tok)
            except Exception:
                pass
        done = time.monotonic()
        if bin_missing:
            frozen = frozenset()
            next_ttl = _TS_HOSTS_TTL_S
            next_last_ok_ts = 0.0
        elif probe_ok and hosts:
            frozen = frozenset(hosts)
            next_ttl = _TS_HOSTS_TTL_S
            next_last_ok_ts = done
        elif probe_ok:
            # Authoritative empty status (e.g., logged out): clear allowlist immediately
            frozen = frozenset()
            next_ttl = _TS_HOSTS_TTL_S
            next_last_ok_ts = 0.0
        elif prev_hosts and prev_last_ok_ts > 0.0 and (done - prev_last_ok_ts) < _TS_HOSTS_STALE_GRACE_S:
            # Transient CLI timeout/error under load: preserve last-known-good strictly within grace window
            frozen = prev_hosts
            remaining_grace = max(0.0, _TS_HOSTS_STALE_GRACE_S - (done - prev_last_ok_ts))
            next_ttl = min(_TS_HOSTS_FAIL_TTL_S, remaining_grace)
            next_last_ok_ts = prev_last_ok_ts
        else:
            # Grace window exceeded or no prior hosts: fail closed with short retry backoff
            frozen = frozenset()
            next_ttl = _TS_HOSTS_FAIL_TTL_S
            next_last_ok_ts = 0.0
        with _TS_HOSTS_CACHE_LOCK:
            if int(_TS_HOSTS_CACHE.get("gen") or 0) == my_gen:
                _TS_HOSTS_CACHE["ts"] = done
                _TS_HOSTS_CACHE["last_ok_ts"] = next_last_ok_ts
                _TS_HOSTS_CACHE["loaded"] = True
                _TS_HOSTS_CACHE["hosts"] = frozen
                _TS_HOSTS_CACHE["ttl"] = next_ttl
                _TS_HOSTS_CACHE["refreshing"] = False
                _TS_HOSTS_CACHE["refresh_event"] = None
                my_event.set()
                return frozen
            my_event.set()
            return _TS_HOSTS_CACHE["hosts"]
    except BaseException:
        with _TS_HOSTS_CACHE_LOCK:
            if int(_TS_HOSTS_CACHE.get("gen") or 0) == my_gen:
                _TS_HOSTS_CACHE["refreshing"] = False
                _TS_HOSTS_CACHE["refresh_event"] = None
        my_event.set()
        raise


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


def _get_lan_allowed_hosts(detect_ipv4s_fn=None, detect_ipv6s_fn=None):
    """Return cached (15s TTL) set of LAN IPv4/IPv6 addresses and local hostnames for 0.0.0.0 mode."""
    ipv4_fn = _detect_lan_ipv4s if detect_ipv4s_fn is None else detect_ipv4s_fn
    ipv6_fn = _detect_lan_ipv6s if detect_ipv6s_fn is None else detect_ipv6s_fn
    now = time.monotonic()
    fn_key = (id(ipv4_fn), id(ipv6_fn))
    with _LAN_HOSTS_CACHE_LOCK:
        if (
            _LAN_HOSTS_CACHE["fn_id"] == fn_key
            and (now - _LAN_HOSTS_CACHE["ts"]) < _LAN_HOSTS_TTL_S
            and _LAN_HOSTS_CACHE["hosts"]
        ):
            return _LAN_HOSTS_CACHE["hosts"]
    hosts = set()
    for ip in ipv4_fn():
        tok = _canonicalize_host_token(ip)
        if tok:
            hosts.add(tok)
    for ip6 in ipv6_fn():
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
        _LAN_HOSTS_CACHE["fn_id"] = fn_key
        _LAN_HOSTS_CACHE["hosts"] = frozen
    return frozen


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
        if is_within_root(canon, denied, case_insensitive=True):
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
            if is_within_root(canon, cfg_real, case_insensitive=True):
                raise HostPathDeniedError("access denied for sensitive configuration file")

    # Inside ~/.bambuild (and BAM_STATE_DIR), allow read/list ONLY for project working/upload/download/handoff subdirs
    # (blocking printers.json, desktop_settings.json, server.lock, ams_cache.json, workspace_session.json, etc.)
    state_dirs, safe_bambuild_subdirs = _safe_bambuild_subdirs(home)
    if any(is_within_root(canon, sd, case_insensitive=True) for sd in state_dirs):
        if purpose == "write":
            raise HostPathDeniedError("write access denied for protected configuration path")
        if not any(is_within_root(canon, sub, case_insensitive=True) for sub in safe_bambuild_subdirs):
            raise HostPathDeniedError("access denied for sensitive BamBuild state path")

    base_l = os.path.basename(canon).casefold()
    if base_l == ".env" or base_l.startswith(".env."):
        raise HostPathDeniedError("access denied for sensitive file")
    cfg_root = os.path.realpath(os.path.join(home, ".config"))
    if is_within_root(canon, cfg_root, case_insensitive=True):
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
            if is_within_root(canon, wd, case_insensitive=True):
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

    if any(is_within_root(canon, r, case_insensitive=is_win) for r in roots):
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


validate_hub_path = _validate_hub_path


def peer_ip_from_address(client_address):
    """Extract normalized lowercase peer IP from a TCP `(host, port)` tuple."""
    if isinstance(client_address, (tuple, list)) and client_address:
        return str(client_address[0] or "").split("%", 1)[0].strip().lower()
    return ""


def is_remote_request(client_address, headers):
    """Return True if the request came from a non-loopback peer, through a reverse proxy, or with a non-loopback Host."""
    peer = peer_ip_from_address(client_address)
    if peer not in LOOPBACK_PEERS:
        return True
    for hdr in PROXY_HEADERS:
        if (headers.get(hdr) or "").strip():
            return True
    raw_host = (headers.get("Host") or "").strip()
    if raw_host:
        host_name = _parse_host_header(raw_host)
        if not host_name or host_name not in LOOPBACK_HOSTS:
            return True
    return False


def is_direct_loopback(client_address, headers):
    """Return True iff peer is loopback, no proxy headers exist, and Host header is loopback."""
    if is_remote_request(client_address, headers):
        return False
    raw_host = (headers.get("Host") or "").strip()
    if not raw_host:
        return False
    host_name = _parse_host_header(raw_host)
    return bool(host_name and host_name in LOOPBACK_HOSTS)


def check_host_header(
    headers,
    *,
    request_version="HTTP/1.1",
    bind_host="127.0.0.1",
    lan_hosts_fn=None,
    client_address=None,
    tailscale_hosts_fn=None,
):
    """Return True iff the HTTP Host header satisfies the DNS-rebinding allowlist."""
    raw_host = (headers.get("Host") or "").strip()
    if not raw_host:
        return str(request_version or "HTTP/1.1").upper() == "HTTP/1.0"

    host_name = _parse_host_header(raw_host)
    if not host_name:
        return False
    if host_name in LOOPBACK_HOSTS:
        return True
    if host_name in _env_allowed_hosts():
        return True
    if host_name in _settings_allowed_hosts():
        return True
    peer_is_loopback = (
        peer_ip_from_address(client_address) in LOOPBACK_PEERS
        if client_address is not None
        else False
    )
    if peer_is_loopback or bind_host == "0.0.0.0":
        ts_getter = _get_tailscale_allowed_hosts if tailscale_hosts_fn is None else tailscale_hosts_fn
        if host_name in ts_getter():
            return True
    if bind_host == "0.0.0.0":
        getter = _get_lan_allowed_hosts if lan_hosts_fn is None else lan_hosts_fn
        if host_name in getter():
            return True
    return False


def check_origin_headers(client_address, headers):
    """Validate Sec-Fetch-Site and Origin headers; returns `(True, None)` or `(False, error_msg)`."""
    sec_site = str(headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_site == "cross-site":
        return False, "forbidden cross-site request"

    origin = headers.get("Origin")
    if origin is None or not str(origin).strip():
        return True, None
    raw_origin = str(origin).strip()
    if raw_origin.lower() == "null":
        return False, "forbidden origin"
    try:
        parsed = urllib.parse.urlsplit(raw_origin)
        origin_scheme = (parsed.scheme or "").strip().lower()
        origin_host = (parsed.hostname or "").strip().lower()
        origin_port = parsed.port
    except ValueError:
        return False, "forbidden origin"
    if origin_scheme not in ("http", "https") or not origin_host:
        return False, "forbidden origin"
    origin_eff_port = origin_port if origin_port is not None else (443 if origin_scheme == "https" else 80)

    peer_is_loopback = peer_ip_from_address(client_address) in LOOPBACK_PEERS
    if peer_is_loopback:
        xfp = (headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if xfp and xfp not in ("http", "https"):
            return False, "forbidden cross-origin request"
        expected_scheme = xfp or "http"
    else:
        # Never honor spoofed X-Forwarded-Proto from non-loopback peers
        expected_scheme = "http"
    if origin_scheme != expected_scheme:
        return False, "forbidden cross-origin request"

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
            origin_host in LOOPBACK_HOSTS and req_host in LOOPBACK_HOSTS
        )
        if not host_ok:
            return False
        if req_port is not None:
            return origin_eff_port == req_port
        return origin_eff_port == (443 if expected_scheme == "https" else 80)

    raw_host = (headers.get("Host") or "").strip()
    if _matches_target_host(raw_host):
        return True, None

    # Allow reverse-proxy / Tailscale Serve forwarding when TCP peer & backend Host are loopback
    if raw_host and peer_is_loopback:
        base_host = _parse_host_header(raw_host) or ""
        if base_host in LOOPBACK_HOSTS:
            xfh = (headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
            if xfh and _matches_target_host(xfh):
                return True, None

    return False, "forbidden cross-origin request"
