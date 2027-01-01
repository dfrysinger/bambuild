"""Config-driven multi-printer, smart-plug, AMS-cache, and bsgui adapter.

Public-repo clean: all printer endpoints, plug IDs, capabilities, and optional
external video-mode file paths come from BAM_PRINTERS_CONFIG (or localhost
defaults). Never hardcodes personal hostnames, entity IDs, paths, or secrets.
"""
import ipaddress
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from bambu_core import drying_gcode, platform_paths
from bambu_core.printer_specs import (  # noqa: F401
    AMS3H_UNIT_ID,
    AMS3P_UNIT_ID,
    AMS_DRYING_MAX_TEMP_C,
    AMS_DRYING_PRESETS,
    AMS_DRYING_ROTATES_TRAY,
    AMS_HT_UNIT_IDS,
    AMS_TYPE_NAMES,
    BUSY_STATES,
    CAMERA_LABELS,
    CANONICAL_AMS_SLOTS,
    PRINTER_MODEL_CAPABILITIES,
    PRINTER_SPECS,
    RACK_SLOT_COUNTS,
    _MODEL_ID_ALIASES,
    _SAFE_CAM_ID_RE,
    _SLOT_LABEL_RE,
    _ams_topology,
    _opt_temp_float,
    ams_unit_is_manual_assist,
    ams_unit_is_rack,
    ams_unit_max_dry_temp_c,
    ams_unit_supports_drying,
    camera_labels_for_printer,
    camera_protocol_for_model,
    filament_preset_tag_for_model,
    format_ams_slot,
    format_tray_now,
    is_printer_thermally_safe,
    is_rfc1918_lan_ipv4,
    normalize_bsgui_slot,
    normalize_printer_model,
    parse_ams_slot,
    parse_ams_type,
    plate_family_for_model,
    printer_cameras,
    printer_capabilities_for_model,
    printer_is_enclosed,
    process_preset_tag_for_model,
    redact_credentials,
    resolve_exclude_mm,
    resolve_printer_model,
    sanitize_camera_id,
    slicer_machine_name_for_model,
    slot_to_gateway_index,
)
from workspace import filaments
from workspace import sidecar_sensors
from workspace.camera_pool import CameraPool, _CameraStreamWorker  # noqa: F401
from cloud import bambu_cloud as cloud_bambu
from cloud import camera as cloud_camera
from cloud import lan_printer as cloud_lan
from cloud import status_store as cloud_status_store

_DEFAULT_CONFIG_PATH = os.path.join(platform_paths.bambuild_state_dir(), "printers.json")
DEFAULT_CONFIG_PATH = _DEFAULT_CONFIG_PATH
_DEFAULT_AMS_CACHE_PATH = os.path.join(platform_paths.bambuild_state_dir(), "ams_cache.json")
DEFAULT_AMS_CACHE_PATH = _DEFAULT_AMS_CACHE_PATH


def _default_config_path():
    if DEFAULT_CONFIG_PATH != _DEFAULT_CONFIG_PATH:
        return os.path.expanduser(DEFAULT_CONFIG_PATH)
    return os.path.join(platform_paths.bambuild_state_dir(), "printers.json")


def _default_ams_cache_path():
    if DEFAULT_AMS_CACHE_PATH != _DEFAULT_AMS_CACHE_PATH:
        return os.path.expanduser(DEFAULT_AMS_CACHE_PATH)
    return os.path.join(platform_paths.bambuild_state_dir(), "ams_cache.json")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_SAFE_ARCHIVE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _unique_tmp(path):
    """Build a collision-free atomic tempfile path containing PID, TID, and random UUID."""
    return "%s.tmp.%d.%d.%s" % (path, os.getpid(), threading.get_ident(), uuid.uuid4().hex[:8])

STAGE_NAMES = {
    0: "Printing",
    1: "Auto bed leveling",
    2: "Heatbed preheating",
    3: "Sweeping XY mech",
    4: "Changing filament",
    5: "Paused (M400)",
    6: "Paused (filament runout)",
    7: "Heating hotend",
    8: "Calibrating extrusion",
    9: "Scanning bed surface",
    10: "Inspecting first layer",
    11: "Identifying build plate",
    12: "Calibrating micro lidar",
    13: "Homing toolhead",
    14: "Cleaning nozzle tip",
    15: "Checking extruder temp",
    16: "Paused by user",
    17: "Paused (front cover fell)",
    18: "Calibrating micro lidar",
    19: "Calibrating extrusion flow",
    20: "Paused (nozzle temp malfunction)",
    21: "Paused (bed temp malfunction)",
    22: "Filament unloading",
    23: "Paused (skipped step)",
    24: "Filament loading",
    25: "Calibrating motor noise",
    26: "Paused (AMS lost)",
    27: "Paused (low fan speed)",
    28: "Paused (chamber temp)",
    29: "Cooling chamber",
    30: "Paused by G-code",
    31: "Motor noise showoff",
    32: "Paused (nozzle filament covered)",
    33: "Paused (cutter error)",
    34: "Paused (first layer error)",
    35: "Paused (nozzle clog)",
    255: "Idle",
}

SPEED_LEVEL_LABELS = {
    1: ("Silent", 50),
    2: ("Standard", 100),
    3: ("Sport", 124),
    4: ("Ludicrous", 166),
}

class PrinterConfigError(ValueError):
    """Raised when a printer configuration violates local-host filesystem rules."""


class PrinterBusyError(RuntimeError):
    """Raised when a destructive printer operation is blocked by an active print or busy state."""


class AdapterError(RuntimeError):
    """Raised when a gateway or bsgui HTTP call fails."""


_SAFE_PRINTER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SAFE_HOSTNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_SAFE_SERIAL_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def list_supported_models():
    """Return sorted metadata for all 16 Bambu Lab models in PRINTER_SPECS."""
    out = []
    for key, spec in PRINTER_SPECS.items():
        raw_name = str(spec.get("slicer_machine_name") or key)
        label = re.sub(r"^Bambu\s+Labs?\s+", "", raw_name).strip() or key
        out.append({
            "id": key,
            "label": label,
            "bed_mm": [float(spec["bed_mm"][0]), float(spec["bed_mm"][1])],
            "max_z_mm": float(spec["max_z_mm"]),
            "nozzle_count": int(spec.get("nozzle_count") or 1),
            "camera_protocol": spec.get("camera_protocol") or "tls_jpeg",
            "plate_family": spec.get("plate_family") or "p_series",
            "default_ams_slots": int(spec.get("default_ams_slots") or 4),
        })
    out.sort(key=lambda m: (m["label"].lower(), m["id"]))
    return out


def _validate_host_or_ip(raw_ip):
    ip = str(raw_ip or "").strip()
    if not ip:
        return ""
    if any(ch.isspace() or ord(ch) < 32 for ch in ip):
        raise ValueError("invalid printer IP/host: whitespace or control characters are not allowed")
    if "/" in ip or "@" in ip:
        raise ValueError("invalid printer IP/host: %r" % ip)
    try:
        ipaddress.ip_address(ip)
        return ip
    except ValueError:
        pass
    if not _SAFE_HOSTNAME_RE.fullmatch(ip):
        raise ValueError("invalid printer IP/host: %r" % ip)
    return ip


def _is_loopback(url):
    try:
        parsed = urllib.parse.urlparse(str(url or ""))
        host = (parsed.hostname or "").lower()
        return host in LOOPBACK_HOSTS
    except ValueError:
        return False


def _validate_http_url(raw_url, field_name):
    url = str(raw_url or "").strip().rstrip("/")
    if not url:
        return ""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("invalid %s: %r" % (field_name, url))
    return url


def validate_printer_config(p):
    """Enforce Phase 1 single-host filesystem contract (Non-Goal #8 / §5.4)."""
    shared_fs = bool(p.get("shared_fs", False))
    for key in ("gateway_url", "bsgui_url"):
        url = p.get(key)
        if url:
            parsed = urllib.parse.urlparse(str(url))
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                raise PrinterConfigError("printer %r has invalid %s (%s)" % (p.get("id"), key, url))
            if not _is_loopback(url) and not shared_fs:
                raise PrinterConfigError(
                    "printer %r uses non-loopback %s (%s) without shared_fs=true" % (p.get("id"), key, url)
                )
    return p


_MACOS_DEFAULT_BSGUI_URL = "http://127.0.0.1:8011"
MAX_HANDOFF_FILES = 20


def _default_bsgui_url():
    """Return default bsgui_url for the current OS (only synthesized on macOS unless BSGUI_URL is set)."""
    env_bs = str(os.environ.get("BSGUI_URL") or "").strip()
    if env_bs:
        return _validate_http_url(env_bs, "bsgui_url")
    if sys.platform == "darwin":
        return _MACOS_DEFAULT_BSGUI_URL
    return ""


def _effective_bsgui_url(printer):
    """Return the active bsgui_url for `printer`, ignoring legacy macOS :8011 defaults on Windows/Linux."""
    raw = str((printer or {}).get("bsgui_url") or "").strip().rstrip("/")
    if not raw:
        return ""
    if sys.platform != "darwin" and raw == _MACOS_DEFAULT_BSGUI_URL and not str(os.environ.get("BSGUI_URL") or "").strip():
        return ""
    return raw


def _find_bambu_connect_binary():
    """Locate Bambu Connect app/executable if installed on the current OS."""
    return platform_paths.find_bambu_connect_binary()


def _find_bambu_studio_opener():
    """Locate Bambu Studio app/executable if installed on the current OS."""
    cand = platform_paths.default_slicer_app_path("bambu")
    if sys.platform == "darwin":
        if cand and os.path.isdir(cand):
            return cand
        return None
    if cand and os.path.isfile(cand):
        return cand
    return None


def _is_loopback_bsgui_listening(url, timeout_s=0.35):
    """Return True if the synthesized loopback bsgui TCP port is accepting connections."""
    try:
        parsed = urllib.parse.urlparse(str(url))
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def _prune_handoff_dir(handoff_dir, max_files=MAX_HANDOFF_FILES, keep_path=None):
    """Keep at most `max_files` newest `.3mf` files in `handoff_dir`, never deleting `keep_path`."""
    keep_real = os.path.realpath(keep_path) if keep_path else None
    try:
        entries = []
        for nm in os.listdir(handoff_dir):
            if not nm.lower().endswith(".3mf"):
                continue
            fp = os.path.join(handoff_dir, nm)
            if not os.path.isfile(fp):
                continue
            try:
                st = os.stat(fp)
                entries.append((st.st_mtime, nm, fp))
            except OSError:
                continue
        if len(entries) <= max_files:
            return
        entries.sort(key=lambda item: (item[0], item[1]))
        to_drop = len(entries) - max_files
        dropped = 0
        for _, _, old_fp in entries:
            if dropped >= to_drop:
                break
            if keep_real and os.path.realpath(old_fp) == keep_real:
                continue
            try:
                os.unlink(old_fp)
                dropped += 1
            except OSError:
                pass
    except OSError:
        pass


def _open_handoff_file(file_path, target_app=None):
    """Open `file_path` in the target slicer/Bambu Connect app or OS default handler (non-blocking)."""
    plat = str(sys.platform).lower()
    if plat == "darwin":
        argv = ["open", "-a", target_app, file_path] if target_app else ["open", file_path]
        try:
            subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except OSError:
            if target_app:
                try:
                    subprocess.Popen(
                        ["open", file_path],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    return True
                except OSError:
                    return False
            return False
    if plat.startswith("win"):
        if target_app and os.path.isfile(target_app):
            try:
                subprocess.Popen(
                    [target_app, file_path],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    **platform_paths.popen_detached_kwargs("win32"),
                )
                return True
            except OSError:
                pass
        startfile = getattr(os, "startfile", None)
        if callable(startfile):
            try:
                startfile(file_path)
                return True
            except OSError:
                return False
        return False
    # Linux / POSIX
    if target_app and os.path.isfile(target_app):
        try:
            subprocess.Popen(
                [target_app, file_path],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **platform_paths.popen_detached_kwargs("linux"),
            )
            return True
        except OSError:
            pass
    opener = shutil.which("xdg-open")
    if opener:
        try:
            subprocess.Popen(
                [opener, file_path],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **platform_paths.popen_detached_kwargs("linux"),
            )
            return True
        except OSError:
            return False
    return False


def default_printer_config():
    gw = os.environ.get("PRINTER_GATEWAY_URL") or "http://127.0.0.1:8010"
    bs = _default_bsgui_url()
    vm = os.environ.get("BAM_VIDEO_MODE_FILE") or None
    return {
        "id": "p1s-default",
        "name": "P1S",
        "model": "P1S",
        "asset": "printer-p1s.png",
        "printer_num": 1,
        "bed_mm": [256.0, 256.0],
        "max_z_mm": 250.0,
        "exclude_mm": [0.0, 0.0, 18.0, 28.0],
        "gateway_url": gw.rstrip("/"),
        "bsgui_url": bs.rstrip("/"),
        "smart_plug_id": 1,
        "video_mode_file": vm,
        "shared_fs": False,
        "capabilities": {
            "ams": True,
            "flow_calibration": False,
            "preheat_soak": True,
            "max_bed_temp_c": 100,
        },
    }


def normalize_gateway_url(url):
    """Canonicalize a gateway base URL for shared-gateway peer comparison."""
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


def resolve_gateway_printer_num(printer, all_printers=None):
    """Resolve gateway printer_num, failing closed when a non-default printer omits it on a shared gateway.

    - Explicit positive integer `printer_num` -> return `int(printer_num)`.
    - Missing/None `printer_num` on `p1s-default` OR when this printer is the sole configured
      printer using that `gateway_url` -> allow legacy fallback `1`.
    - Otherwise -> fail closed with `AdapterError`.
    """
    if not isinstance(printer, dict):
        raise AdapterError("invalid printer config for gateway request")
    raw_num = printer.get("printer_num")
    if isinstance(raw_num, bool):
        raise AdapterError("gateway printer %r has invalid printer_num %r" % (printer.get("id"), raw_num))
    if raw_num is not None:
        try:
            num = int(raw_num)
        except (TypeError, ValueError):
            raise AdapterError("gateway printer %r has invalid printer_num %r" % (printer.get("id"), raw_num))
        if num >= 1:
            return num
        raise AdapterError("gateway printer %r has invalid printer_num %r" % (printer.get("id"), raw_num))

    pid = str(printer.get("id") or "").strip()
    if pid == "p1s-default":
        return 1

    gw = normalize_gateway_url(printer.get("gateway_url"))
    if gw and all_printers is not None:
        other_peers = [
            p for p in all_printers
            if isinstance(p, dict)
            and normalize_gateway_url(p.get("gateway_url")) == gw
            and p is not printer
            and (not pid or str(p.get("id") or "").strip() != pid)
        ]
        if not other_peers:
            return 1
        raise AdapterError(
            "gateway printer %r is missing explicit printer_num on shared gateway" % printer.get("id")
        )
    if not pid:
        return 1
    if all_printers is None:
        raise AdapterError(
            "gateway printer %r is missing explicit printer_num on shared gateway" % printer.get("id")
        )
    return 1


def load_printers(config_path=None):
    """Load and validate 0..N printer configurations.

    When `printers.json` does not exist:
      - If `PRINTER_GATEWAY_URL` is explicitly set (legacy gateway mode), synthesizes
        an in-memory default `p1s-default`.
      - Otherwise returns `[]` so fresh installs start in a clean empty state without
        polling a phantom dead localhost gateway.
    Explicitly persisted `{"printers": []}` always returns `[]`.
    Only inherits `BAM_VIDEO_MODE_FILE` on `p1s-default` or when explicitly specified.
    """
    path = config_path or os.environ.get("BAM_PRINTERS_CONFIG") or _default_config_path()
    path = os.path.expanduser(path)
    raw_list = None
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and isinstance(data.get("printers"), list):
                raw_list = data["printers"]
            elif isinstance(data, list):
                raw_list = data
        except (OSError, ValueError):
            raw_list = None
    if raw_list is None:
        if str(os.environ.get("PRINTER_GATEWAY_URL") or "").strip():
            synth = default_printer_config()
            synth["_synthesized_default"] = True
            raw_list = [synth]
        else:
            return []
    elif len(raw_list) == 0:
        return []

    out = []
    for idx, item in enumerate(raw_list, 1):
        item_dict = item or {}
        base = default_printer_config()
        is_default_entry = (
            item_dict.get("id") == "p1s-default"
            or (item_dict.get("id") is None and len(raw_list) == 1)
        )
        if not is_default_entry and not item_dict.get("id"):
            base["id"] = "printer-%d" % idx
        is_direct_lan = bool(item_dict.get("ip") or item_dict.get("lan_ip"))
        is_cloud_entry = str(item_dict.get("source") or "").strip().lower() == "cloud"
        has_legacy_gateway_hint = bool(item_dict.get("gateway_url") or item_dict.get("printer_num") is not None)
        if not is_default_entry and "video_mode_file" not in item_dict:
            base["video_mode_file"] = None
        if not is_default_entry and "smart_plug_id" not in item_dict:
            base["smart_plug_id"] = None
        if not is_default_entry and "printer_num" not in item_dict:
            base["printer_num"] = None
        if (is_direct_lan or is_cloud_entry or (not is_default_entry and not has_legacy_gateway_hint)) and not item_dict.get("gateway_url"):
            base["gateway_url"] = ""
            base["bsgui_url"] = ""
            base["smart_plug_id"] = None
        norm_model = normalize_printer_model(item_dict.get("model") or base["model"]) or "P1S"
        if not is_default_entry and "asset" not in item_dict:
            base["asset"] = "printer-%s.svg" % norm_model.lower().replace("_", "-")
        model_caps = printer_capabilities_for_model(item_dict.get("model") or base["model"])
        base["bed_mm"] = list(model_caps["bed_mm"])
        base["max_z_mm"] = float(model_caps["max_z_mm"])
        base["exclude_mm"] = list(model_caps["exclude_mm"])
        base["capabilities"].update({
            k: v for k, v in model_caps.items() if k not in ("bed_mm", "max_z_mm", "exclude_mm")
        })
        merged = dict(base)
        merged.update(item_dict)
        merged["exclude_mm"] = list(resolve_exclude_mm(merged.get("exclude_mm"), default=model_caps["exclude_mm"]))
        caps = dict(base["capabilities"])
        caps.update(item_dict.get("capabilities") or {})
        merged["capabilities"] = caps
        if not merged.get("id"):
            merged["id"] = "printer-%d" % idx
        merged["gateway_url"] = str(merged.get("gateway_url") or "").rstrip("/")
        merged["bsgui_url"] = str(merged.get("bsgui_url") or "").rstrip("/")
        validate_printer_config(merged)
        out.append(merged)
    return out


def is_ams_scanning_status(raw_ams_main):
    """Return True when Bambu raw ams_status main code indicates active scan/load/cal (not Idle=0 or Assist=3)."""
    try:
        raw = int(raw_ams_main or 0)
    except (TypeError, ValueError):
        return False
    # Bambu ams_status main codes (high byte when raw >= 256):
    # 0 = Idle, 1 = Filament Change, 2 = RFID Scan, 3 = Assist (normal print feed), 4 = Calibration.
    code = ((raw >> 8) & 0xFF) if raw >= 256 else raw
    return code not in (0, 3)


def reconcile_power_and_cloud_status(status, plug_state, plug_on_since=None, now=None):
    """Single-source-of-truth hardware reconciliation: physical smart plug beats stale Cloud MQTT.

    Truth table:
      Row 1: plug_state == "OFF" -> ALWAYS force connected=False, online=False, state="OFFLINE", busy=False.
      Row 2: plug_state == "ON" and recent plug_on_since where cloud status_age_s predates wake (+2s guard)
             -> connected=False, online=False, state="OFFLINE", busy=False, stale_pre_wake=True.
      Row 3: plug_state == "ON" and fresh cloud report -> preserve live cloud state & derive ams_scanning.
      Row 4: plug_state unknown/unavailable -> preserve cloud report without false offline overrides.
    """
    src = dict(status) if isinstance(status, dict) else {}
    now_ts = time.time() if now is None else float(now)

    raw_plug = str(plug_state).strip().upper() if plug_state is not None else ""
    norm_plug = raw_plug if raw_plug in ("ON", "OFF") else None

    connected = bool(src.get("connected"))
    stale_pre_wake = False

    if norm_plug == "OFF":
        # Row 1: Physical mains power OFF always overrides stale Cloud MQTT IDLE/RUNNING.
        connected = False
    elif norm_plug == "ON" and connected and plug_on_since is not None:
        # Row 2: Reject stale pre-power-off Cloud MQTT snapshots while freshly woken printer boots.
        raw_age = src.get("status_age_s")
        if raw_age is not None:
            try:
                if (now_ts - float(raw_age)) < (float(plug_on_since) + 2.0):
                    connected = False
                    stale_pre_wake = True
            except (TypeError, ValueError):
                pass

    if connected:
        # Row 3 (plug ON + fresh cloud) & Row 4 (plug unknown/unavailable + live cloud)
        state = str(src.get("state") or "IDLE").upper()
        busy = state in BUSY_STATES
        ams_scanning = is_ams_scanning_status(src.get("ams_status_main"))
    else:
        state = "OFFLINE"
        busy = False
        ams_scanning = False

    out = dict(src)
    out["connected"] = connected
    out["online"] = connected
    out["state"] = state
    out["busy"] = busy
    out["stale_pre_wake"] = stale_pre_wake
    out["ams_scanning"] = ams_scanning
    out["plug_state"] = norm_plug
    return out


class DefaultHttpClient:
    """Thin stdlib HTTP JSON client (swappable in tests)."""

    def request_json(self, method, url, body=None, timeout=15.0):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                return resp.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as e:
            try:
                raw = e.read().decode("utf-8", "replace") if e.fp else ""
            finally:
                try:
                    e.close()
                except Exception:
                    pass
            try:
                payload = json.loads(raw) if raw.strip() else {"error": str(e)}
            except ValueError:
                payload = {"error": raw or str(e)}
            return e.code, payload
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            raise AdapterError("%s %s failed: %s" % (method, url, e))


def _http_json(method, url, body=None, timeout=5.0):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        code = resp.getcode()
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        parsed = {"raw": raw.decode("utf-8", errors="replace")}
    return code, parsed


class DirectPlugAdapter:
    """Zero-HA LAN smart plug adapter (Shelly Gen2 RPC / Gen1 HTTP / gateway fallback)."""

    @staticmethod
    def status(printer, gateway_plug_fn=None):
        """Return dict: {state: 'ON'|'OFF'|None, power_w: float|None, reachable: bool, backend: str}."""
        backend = str(printer.get("plug_backend") or "").strip().lower()
        host = str(printer.get("plug_host") or "").strip()
        if backend == "none":
            return {"state": None, "power_w": None, "reachable": False, "backend": "none"}
        if backend == "shelly_gen2" and host:
            base = host if host.startswith("http") else ("http://" + host)
            try:
                _, d = _http_json("GET", base.rstrip("/") + "/rpc/Switch.GetStatus?id=0", timeout=4.0)
                st = "ON" if d.get("output") else "OFF"
                pw = d.get("apower")
                return {
                    "state": st,
                    "power_w": float(pw) if isinstance(pw, (int, float)) else None,
                    "reachable": True,
                    "backend": "shelly_gen2",
                }
            except Exception:
                return {"state": None, "power_w": None, "reachable": False, "backend": "shelly_gen2"}
        if backend == "shelly_gen1" and host:
            base = host if host.startswith("http") else ("http://" + host)
            try:
                _, d = _http_json("GET", base.rstrip("/") + "/status", timeout=4.0)
                relays = d.get("relays") or [{}]
                meters = d.get("meters") or [{}]
                st = "ON" if relays[0].get("ison") else "OFF"
                pw = meters[0].get("power")
                return {
                    "state": st,
                    "power_w": float(pw) if isinstance(pw, (int, float)) else None,
                    "reachable": True,
                    "backend": "shelly_gen1",
                }
            except Exception:
                return {"state": None, "power_w": None, "reachable": False, "backend": "shelly_gen1"}
        if gateway_plug_fn is not None:
            res = gateway_plug_fn(printer)
            if isinstance(res, dict):
                return {
                    "state": res.get("state"),
                    "power_w": res.get("power_w"),
                    "reachable": bool(res.get("reachable", res.get("state") is not None)),
                    "backend": "gateway",
                }
            return {"state": res, "power_w": None, "reachable": res is not None, "backend": "gateway"}
        return {"state": None, "power_w": None, "reachable": False, "backend": "none"}

    @staticmethod
    def set_power(printer, on, gateway_set_fn=None):
        backend = str(printer.get("plug_backend") or "").strip().lower()
        host = str(printer.get("plug_host") or "").strip()
        if backend == "none":
            raise RuntimeError("no smart plug configured for printer %r" % printer.get("id"))
        if backend == "shelly_gen2" and host:
            base = host if host.startswith("http") else ("http://" + host)
            val = "true" if on else "false"
            _, d = _http_json("GET", base.rstrip("/") + "/rpc/Switch.Set?id=0&on=" + val, timeout=6.0)
            return {"ok": True, "action": "on" if on else "off", "backend": "shelly_gen2", "response": d}
        if backend == "shelly_gen1" and host:
            base = host if host.startswith("http") else ("http://" + host)
            turn = "on" if on else "off"
            _, d = _http_json("GET", base.rstrip("/") + "/relay/0?turn=" + turn, timeout=6.0)
            return {"ok": True, "action": turn, "backend": "shelly_gen1", "response": d}
        if gateway_set_fn is not None:
            return gateway_set_fn(printer, on)
        raise RuntimeError("no smart plug backend available for printer %r" % printer.get("id"))


class PrinterManager:
    """Stateless-plus-AMS-cache adapter to printer_gateway (:8010) and bsgui (:8011)."""

    def __init__(self, printers=None, config_path=None, ams_cache_path=None, http_client=None):
        self.config_path = os.path.expanduser(
            config_path or os.environ.get("BAM_PRINTERS_CONFIG") or _default_config_path()
        )
        self._config_lock = threading.Lock()
        self._config_io_lock = threading.Lock()
        self.printers = list(printers) if printers is not None else load_printers(self.config_path)
        self.by_id = {p["id"]: p for p in self.printers}
        self.ams_cache_path = os.path.expanduser(
            ams_cache_path or os.environ.get("BAM_AMS_CACHE") or _default_ams_cache_path()
        )
        self._ams_cache_lock = threading.Lock()
        self._ams_cache_io_lock = threading.Lock()
        self._ams_cache_mem = None
        self.http = http_client or DefaultHttpClient()
        self._plug_on_since = {}     # printer_id -> unix ts when plug transitioned OFF->ON (blocks stale pre-boot MQTT)
        self._last_plug_state = {}   # printer_id -> last observed 'ON'/'OFF'
        self._last_status = {}       # printer_id -> (unix ts, status_dict) for instant non-blocking Print Drawer open
        self._refresh_lock = threading.Lock()
        self._refreshing = set()     # printer_ids with an in-flight background status refresh
        self._camera_pool = CameraPool()
        self._cam_cache = self._camera_pool._cam_cache
        self._cam_frame_seq = self._camera_pool._cam_frame_seq
        self._cam_locks = self._camera_pool._cam_locks
        self._cam_locks_guard = self._camera_pool._cam_locks_guard
        self._cam_stream_cond = self._camera_pool._cam_stream_cond
        self._active_tls_streams = self._camera_pool._active_tls_streams
        self._cam_workers = self._camera_pool._cam_workers
        self._cam_workers_guard = self._camera_pool._cam_workers_guard
        self._lan_clients = {}       # printer_id -> (conn_key, BambuLanClient)
        self._lan_clients_guard = threading.Lock()
        self._cloud_hub = None
        self._cloud_hub_lock = threading.Lock()
        self._cloud_access_codes = {}  # serial -> dev_access_code (in memory only, guarded by _config_lock)
        self._cloud_online_hints = {}  # serial -> bool from latest /user/bind (guarded by _config_lock)
        self._cloud_sync_lock = threading.Lock()
        self._last_cloud_sync_at = 0.0
        self._cloud_sync_status = {"synced": False, "last_sync_at": None, "cloud_count": 0, "error": None}
        self._lan_scan_lock = threading.Lock()
        self._lan_scan_cond = threading.Condition(self._lan_scan_lock)
        self._lan_scan_inflight = False
        self._lan_scan_cache = None  # (mono_ts, raw_res)

    @staticmethod
    def has_smart_plug(printer):
        if not isinstance(printer, dict):
            return False
        plug_backend = str(printer.get("plug_backend") or "").strip().lower()
        return (
            printer.get("smart_plug_id") is not None
            or plug_backend in ("shelly_gen2", "shelly_gen1")
        )

    @staticmethod
    def _is_direct_lan(printer):
        if not isinstance(printer, dict) or printer.get("gateway_url"):
            return False
        host = str(printer.get("ip") or printer.get("lan_ip") or "").strip()
        serial = str(printer.get("serial") or "").strip()
        code = str(printer.get("access_code") or "").strip()
        return bool(host and serial and code)

    @staticmethod
    def _is_cloud_printer(printer):
        if not isinstance(printer, dict):
            return False
        return str(printer.get("source") or "").strip().lower() == "cloud" and bool(str(printer.get("serial") or "").strip())

    def _is_cloud_mqtt(self, printer):
        if not isinstance(printer, dict) or printer.get("gateway_url") or self._is_direct_lan(printer):
            return False
        return self._is_cloud_printer(printer)

    def _get_cloud_hub(self):
        with self._cloud_hub_lock:
            if self._cloud_hub is None:
                self._cloud_hub = cloud_bambu.BambuCloudMqttHub()
            return self._cloud_hub

    def _get_mqtt_client(self, printer):
        """Return unified Bambu MQTT control/status client (direct LAN or Bambu Cloud), or None."""
        if self._is_direct_lan(printer):
            return self._get_lan_client(printer)
        if self._is_cloud_mqtt(printer):
            serial = str(printer.get("serial") or "").strip()
            hub = self._get_cloud_hub()
            self._sync_cloud_hub_devices()
            return hub.client_for(serial, model=printer.get("model") or "P1S")
        return None

    def _sync_cloud_hub_devices(self):
        with self._config_lock:
            tracked = {}
            for p in self.printers:
                if self._is_cloud_mqtt(p):
                    serial = str(p.get("serial") or "").strip()
                    tracked[serial] = {
                        "model": p.get("model") or "P1S",
                        "online": self._cloud_online_hints.get(serial, True),
                    }
        with self._cloud_hub_lock:
            hub = self._cloud_hub
            if not tracked:
                if hub is not None:
                    hub.set_devices({})
                return
            if hub is None:
                hub = cloud_bambu.BambuCloudMqttHub()
                self._cloud_hub = hub
        hub.set_devices(tracked)

    def _build_cloud_printer_entry_locked(self, dev):
        norm_model = resolve_printer_model(dev.get("model"), dev.get("dev_product_name"), dev.get("dev_model_name"))
        name = str(dev.get("name") or norm_model).strip()[:80] or norm_model
        serial = str(dev.get("dev_id") or "").strip()
        spec = printer_capabilities_for_model(norm_model)
        caps = {k: v for k, v in spec.items() if k not in ("bed_mm", "max_z_mm", "exclude_mm")}
        caps["ams"] = bool(spec.get("default_ams_slots", 4) > 0)
        caps["preheat_soak"] = True
        pid = self._derive_unique_id_locked(name, norm_model)
        next_num = max((int(p.get("printer_num") or 0) for p in self.printers), default=0) + 1
        bsgui_url = _default_bsgui_url()
        entry = {
            "id": pid,
            "name": name,
            "model": norm_model,
            "source": "cloud",
            "serial": serial,
            "plate_family": plate_family_for_model(norm_model),
            "camera_protocol": camera_protocol_for_model(norm_model),
            "asset": "printer-%s.svg" % norm_model.lower().replace("_", "-"),
            "printer_num": next_num,
            "bed_mm": [float(spec["bed_mm"][0]), float(spec["bed_mm"][1])],
            "max_z_mm": float(spec["max_z_mm"]),
            "exclude_mm": list(resolve_exclude_mm(spec.get("exclude_mm"))),
            "gateway_url": "",
            "bsgui_url": bsgui_url,
            "smart_plug_id": None,
            "shared_fs": False,
            "capabilities": caps,
        }
        validate_printer_config(entry)
        return entry

    def _cleanup_printer_resources_locked(self, pid, serial="", drop_workers=None, drop_lan_clients=None):
        """Remove all per-printer caches/locks/workers/clients (must hold _config_lock)."""
        self.by_id.pop(pid, None)
        self._last_status.pop(pid, None)
        self._plug_on_since.pop(pid, None)
        self._last_plug_state.pop(pid, None)
        if serial:
            self._cloud_access_codes.pop(serial, None)
            self._cloud_online_hints.pop(serial, None)
        workers = self._camera_pool.evict_printer_collect(pid)
        if drop_workers is not None:
            drop_workers.extend(workers)
        with self._lan_clients_guard:
            old_lan = self._lan_clients.pop(pid, None)
            if old_lan is not None and drop_lan_clients is not None:
                drop_lan_clients.append(old_lan[1])

    def _is_printer_busy_for_unbind(self, printer, active_pids):
        pid = str(printer.get("id") or "")
        if pid and pid in active_pids:
            return True
        cached = self._last_status.get(pid)
        if cached and isinstance(cached[1], dict):
            st = cached[1]
            if st.get("busy") or str(st.get("state") or "").upper() in BUSY_STATES:
                return True
        serial = str(printer.get("serial") or "").strip()
        if serial:
            with self._cloud_hub_lock:
                hub = self._cloud_hub
            if hub is not None:
                try:
                    hst = hub.get_status(serial, model=printer.get("model") or "P1S", wait_initial_s=0)
                    if hst.get("connected") and str(hst.get("state") or "").upper() in BUSY_STATES:
                        return True
                except Exception:
                    pass
        return False

    def sync_cloud_printers(
        self,
        force=False,
        min_interval_s=20.0,
        fetcher=None,
        active_printer_ids=None,
        active_printer_ids_fn=None,
    ):
        """Reconcile cloud-bound Bambu printers with the owner's Bambu Cloud account (SSOT).

        Cloud printers appear automatically, keep local gateway/smart-plug config if linked,
        never persist access codes to disk, and disappear automatically if unbound from cloud
        (deferring removal while a printer is actively busy/printing).
        Manually added (non-cloud) printers are never modified or removed by cloud sync.
        """
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_cloud_sync_at) < float(min_interval_s):
            return {
                "ok": True,
                "synced": False,
                "throttled": True,
                "added": [],
                "removed": [],
                "deferred_removed": [],
                "changed": False,
                "cloud_count": self._cloud_sync_status.get("cloud_count", 0),
                "printers": self.list_public(),
            }
        if not self._cloud_sync_lock.acquire(blocking=bool(force)):
            return {
                "ok": True,
                "synced": False,
                "in_flight": True,
                "added": [],
                "removed": [],
                "deferred_removed": [],
                "changed": False,
                "cloud_count": self._cloud_sync_status.get("cloud_count", 0),
                "printers": self.list_public(),
            }
        drop_workers = []
        drop_lan_clients = []
        try:
            fetch_fn = fetcher or cloud_bambu.fetch_bound_devices
            _, devices = fetch_fn()
            self._last_cloud_sync_at = time.monotonic()
            if devices is None:
                self._cloud_sync_status = {
                    "synced": False,
                    "last_sync_at": time.time(),
                    "cloud_count": self._cloud_sync_status.get("cloud_count", 0),
                    "error": "Bambu Cloud unavailable or not signed in",
                }
                return {
                    "ok": False,
                    "synced": False,
                    "added": [],
                    "removed": [],
                    "deferred_removed": [],
                    "changed": False,
                    "error": self._cloud_sync_status["error"],
                    "printers": self.list_public(),
                }

            active_pids = set(active_printer_ids or ())

            cloud_by_serial = {}
            for d in devices:
                s = str((d or {}).get("dev_id") or "").strip()
                if not s:
                    continue
                cloud_by_serial[s] = d

            added_ids = []
            removed_ids = []
            deferred_removed = []
            changed = False

            with self._config_lock:
                # Re-read active print job printer IDs under _config_lock (strict lock order:
                # _config_lock -> orchestrator.lock) so cloud unbind cannot race job admission.
                if callable(active_printer_ids_fn):
                    active_pids |= set(active_printer_ids_fn() or ())
                # Update in-memory cloud access codes and online hints under _config_lock
                for s, d in cloud_by_serial.items():
                    code = str(d.get("dev_access_code") or "").strip()
                    if code:
                        self._cloud_access_codes[s] = code
                    else:
                        self._cloud_access_codes.pop(s, None)
                    self._cloud_online_hints[s] = bool(d.get("online", True))

                # 0. Replace synthesized in-memory p1s-default when cloud devices are present
                #    so fresh cloud installs are never trapped on dead localhost :8010
                #    (defer removal if a print/job is actively running on it).
                if cloud_by_serial:
                    keep_non_synth = []
                    for p in self.printers:
                        if p.get("_synthesized_default"):
                            pid = p["id"]
                            if self._is_printer_busy_for_unbind(p, active_pids):
                                deferred_removed.append(pid)
                                keep_non_synth.append(p)
                                continue
                            self._cleanup_printer_resources_locked(
                                pid, drop_workers=drop_workers, drop_lan_clients=drop_lan_clients,
                            )
                            removed_ids.append(pid)
                            changed = True
                        else:
                            keep_non_synth.append(p)
                    self.printers = keep_non_synth

                # 1. Index existing printers by serial
                existing_by_serial = {}
                for p in self.printers:
                    s = str(p.get("serial") or "").strip()
                    if s:
                        existing_by_serial[s] = p

                # 2. Link explicitly configured legacy gateway printers without serial
                #    ONLY when both legacy candidate and unmatched cloud device are unique for that model.
                unmatched_devs = [d for s, d in cloud_by_serial.items() if s not in existing_by_serial]
                legacy_candidates = [
                    p for p in self.printers
                    if not p.get("_synthesized_default")
                    and not str(p.get("serial") or "").strip()
                    and bool(p.get("gateway_url"))
                ]
                legacy_by_model = {}
                for lp in legacy_candidates:
                    lm = resolve_printer_model(lp.get("model"))
                    legacy_by_model.setdefault(lm, []).append(lp)
                for lmodel, cands_for_model in legacy_by_model.items():
                    if len(cands_for_model) != 1:
                        continue
                    matches = [
                        d for d in unmatched_devs
                        if resolve_printer_model(
                            d.get("model"), d.get("dev_product_name"), d.get("dev_model_name")
                        ) == lmodel
                    ]
                    if len(matches) == 1:
                        lp = cands_for_model[0]
                        dev = matches[0]
                        serial = str(dev["dev_id"]).strip()
                        lp["serial"] = serial
                        lp["source"] = "cloud"
                        lp.pop("access_code", None)
                        existing_by_serial[serial] = lp
                        unmatched_devs = [d for d in unmatched_devs if d is not dev]
                        changed = True

                # 3. Update matched cloud printers and add newly bound cloud printers
                for serial, dev in cloud_by_serial.items():
                    norm_model = resolve_printer_model(
                        dev.get("model"), dev.get("dev_product_name"), dev.get("dev_model_name")
                    )
                    if serial in existing_by_serial:
                        ep = existing_by_serial[serial]
                        if ep.get("source") != "cloud" and not self._is_direct_lan(ep):
                            ep["source"] = "cloud"
                            changed = True
                        if ep.get("source") == "cloud":
                            if ep.get("model") != norm_model:
                                spec = printer_capabilities_for_model(norm_model)
                                ep["model"] = norm_model
                                ep["plate_family"] = plate_family_for_model(norm_model)
                                ep["camera_protocol"] = camera_protocol_for_model(norm_model)
                                ep["bed_mm"] = [float(spec["bed_mm"][0]), float(spec["bed_mm"][1])]
                                ep["max_z_mm"] = float(spec["max_z_mm"])
                                ep["exclude_mm"] = list(resolve_exclude_mm(spec.get("exclude_mm")))
                                caps = dict(ep.get("capabilities") or {})
                                caps.update({k: v for k, v in spec.items() if k not in ("bed_mm", "max_z_mm", "exclude_mm")})
                                ep["capabilities"] = caps
                                changed = True
                            cloud_name = str(dev.get("name") or "").strip()[:80]
                            if cloud_name and not ep.get("gateway_url") and ep.get("name") != cloud_name:
                                ep["name"] = cloud_name
                                changed = True
                            # Never leave a cloud access_code persisted in printers.json
                            if "access_code" in ep:
                                ep.pop("access_code", None)
                                changed = True
                    else:
                        entry = self._build_cloud_printer_entry_locked(dev)
                        self.printers.append(entry)
                        self.by_id[entry["id"]] = entry
                        existing_by_serial[serial] = entry
                        added_ids.append(entry["id"])
                        changed = True

                # 4. Remove idle cloud-synced printers no longer present in Bambu Cloud
                keep = []
                kept_cloud_serials = set(cloud_by_serial.keys())
                for p in self.printers:
                    s = str(p.get("serial") or "").strip()
                    if p.get("source") == "cloud" and s and s not in cloud_by_serial:
                        pid = p["id"]
                        if self._is_printer_busy_for_unbind(p, active_pids):
                            deferred_removed.append(pid)
                            kept_cloud_serials.add(s)
                            keep.append(p)
                            continue
                        self._cleanup_printer_resources_locked(
                            pid, serial=s, drop_workers=drop_workers, drop_lan_clients=drop_lan_clients,
                        )
                        removed_ids.append(pid)
                        changed = True
                    else:
                        keep.append(p)
                if len(keep) != len(self.printers):
                    self.printers = keep

                # Prune any leftover in-memory cloud credentials/hints for removed serials
                for stale_s in [k for k in self._cloud_access_codes if k not in kept_cloud_serials]:
                    self._cloud_access_codes.pop(stale_s, None)
                for stale_s in [k for k in self._cloud_online_hints if k not in kept_cloud_serials]:
                    self._cloud_online_hints.pop(stale_s, None)

            if changed:
                self._persist_printers_config()

            self._camera_pool.stop_workers(drop_workers)
            for lc in drop_lan_clients:
                try:
                    lc.close()
                except Exception:
                    pass

            self._sync_cloud_hub_devices()
            with self._cloud_hub_lock:
                hub = self._cloud_hub
            if hub is not None and hasattr(hub, "wake"):
                hub.wake()
            self._cloud_sync_status = {
                "synced": True,
                "last_sync_at": time.time(),
                "cloud_count": len(cloud_by_serial),
                "error": None,
            }
            return {
                "ok": True,
                "synced": True,
                "added": added_ids,
                "removed": removed_ids,
                "deferred_removed": deferred_removed,
                "changed": changed,
                "cloud_count": len(cloud_by_serial),
                "printers": self.list_public(),
            }
        finally:
            self._cloud_sync_lock.release()

    def _get_lan_client(self, printer):
        pid = str(printer.get("id") or "")
        host = str(printer.get("ip") or printer.get("lan_ip") or "").strip()
        serial = str(printer.get("serial") or "").strip()
        code = str(printer.get("access_code") or "").strip()
        model = str(printer.get("model") or "P1S")
        mqtt_port = int(printer.get("mqtt_port") or cloud_lan.DEFAULT_MQTT_PORT)
        ftps_port = int(printer.get("ftps_port") or cloud_lan.DEFAULT_FTPS_PORT)
        conn_key = (host, serial, code, model, mqtt_port, ftps_port)
        old_client = None
        with self._lan_clients_guard:
            existing = self._lan_clients.get(pid)
            if existing is not None:
                old_key, existing_client = existing
                if old_key == conn_key:
                    return existing_client
                old_client = existing_client
            client = cloud_lan.BambuLanClient(
                host=host, serial=serial, access_code=code, model=model,
                mqtt_port=mqtt_port, ftps_port=ftps_port,
            )
            client.start()
            self._lan_clients[pid] = (conn_key, client)
        if old_client is not None:
            try:
                old_client.close()
            except Exception:
                pass
        return client

    def discover_lan_printers(self, timeout_s=3.5, scanner=None, cooldown_s=5.0):
        """Discover Bambu printers on the local network via SSDP and flag any already configured.

        Single-flight + short cooldown cache prevents concurrent/repeated scans from exhausting
        server threads or flooding LAN multicast.
        """
        wait_s = max(0.5, min(5.0, float(timeout_s)))
        if scanner is not None:
            res = scanner(timeout_s=wait_s)
        else:
            res = None
            is_leader = False
            with self._lan_scan_cond:
                now_m = time.monotonic()
                if self._lan_scan_inflight:
                    deadline = now_m + wait_s + 2.0
                    while self._lan_scan_inflight:
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            break
                        self._lan_scan_cond.wait(timeout=rem)
                    if self._lan_scan_cache is not None:
                        res = self._lan_scan_cache[1]
                elif self._lan_scan_cache is not None and (now_m - self._lan_scan_cache[0]) < float(cooldown_s):
                    res = self._lan_scan_cache[1]
                else:
                    self._lan_scan_inflight = True
                    is_leader = True
            if is_leader:
                try:
                    res = cloud_lan.discover_lan_printers(timeout_s=wait_s)
                finally:
                    with self._lan_scan_cond:
                        if res is not None:
                            self._lan_scan_cache = (time.monotonic(), res)
                        self._lan_scan_inflight = False
                        self._lan_scan_cond.notify_all()
            if res is None:
                res = {"ok": True, "printers": [], "port_busy": False, "note": "LAN scan busy; try again shortly."}
        found = list((res or {}).get("printers") or ())
        with self._config_lock:
            by_serial = {
                str(p.get("serial") or "").strip(): p
                for p in self.printers
                if str(p.get("serial") or "").strip()
            }
            by_ip = {
                str(p.get("ip") or p.get("lan_ip") or "").strip(): p
                for p in self.printers
                if str(p.get("ip") or p.get("lan_ip") or "").strip()
            }
        enriched = []
        for item in found:
            s = str(item.get("serial") or "").strip()
            ip = str(item.get("ip") or "").strip()
            existing = by_serial.get(s) or (by_ip.get(ip) if ip else None)
            entry = dict(item)
            entry["already_added"] = existing is not None
            entry["existing_id"] = existing["id"] if existing is not None else None
            entry["existing_source"] = (existing.get("source") or "manual") if existing is not None else None
            enriched.append(entry)
        return {
            "ok": bool((res or {}).get("ok", True)),
            "printers": enriched,
            "port_busy": bool((res or {}).get("port_busy", False)),
            "note": (res or {}).get("note"),
        }

    def close_cloud_hub(self):
        """Close the active Bambu Cloud MQTT hub and clear in-memory cloud credentials."""
        with self._config_lock:
            self._cloud_access_codes.clear()
            self._cloud_online_hints.clear()
        with self._cloud_hub_lock:
            hub = self._cloud_hub
            self._cloud_hub = None
        if hub is not None:
            try:
                hub.close()
            except Exception:
                pass

    def close(self):
        self._camera_pool.close()
        with self._lan_clients_guard:
            items = list(self._lan_clients.values())
            self._lan_clients.clear()
        for _, client in items:
            try:
                client.close()
            except Exception:
                pass
        self.close_cloud_hub()

    @staticmethod
    def _public_printer(p):
        """Return a sanitized UI-facing printer dict (NEVER includes access_code or camera credentials)."""
        caps = dict(p.get("capabilities") or {})
        caps["host_video_capture"] = bool(p.get("video_mode_file"))
        if "enclosed" not in caps:
            caps["enclosed"] = printer_is_enclosed(p.get("model") or "P1S")
        source = str(p.get("source") or "manual").strip().lower()
        if source not in ("cloud", "manual"):
            source = "manual"
        return {
            "id": p["id"],
            "name": p["name"],
            "model": p.get("model") or "P1S",
            "enclosed": bool(caps["enclosed"]),
            "source": source,
            "removable": source != "cloud",
            "plate_family": plate_family_for_model(p.get("model")),
            "asset": p.get("asset") or "printer-p1s.png",
            "bed_mm": [float(x) for x in (p.get("bed_mm") or [256.0, 256.0])],
            "max_z_mm": float(
                p.get("max_z_mm")
                or printer_capabilities_for_model(p.get("model")).get("max_z_mm")
                or 250.0
            ),
            "exclude_mm": list(resolve_exclude_mm(p.get("exclude_mm"))),
            "camera_protocol": p.get("camera_protocol") or camera_protocol_for_model(p.get("model")),
            "has_smart_plug": PrinterManager.has_smart_plug(p),
            "has_access_code": bool(str(p.get("access_code") or "").strip()),
            "cameras": printer_cameras(p),
            "camera_labels": camera_labels_for_printer(p),
            "sidecar_sensors": sidecar_sensors.get_printer_sensors(p),
            "capabilities": caps,
        }

    public_printer = _public_printer

    def has_printer(self, printer_id):
        """Return True iff `printer_id` is currently registered in this PrinterManager."""
        if not printer_id:
            return False
        with self._config_lock:
            return str(printer_id) in self.by_id

    def registration_guard(self):
        """Context manager serializing printer-registration checks with cloud unbind."""
        return self._config_lock

    def list_printers_snapshot(self):
        """Return a thread-safe shallow snapshot of configured printer dicts."""
        with self._config_lock:
            return list(self.printers)

    def list_public(self):
        """Return safe UI-facing printer descriptors (including video_mode capability flag)."""
        snap = self.list_printers_snapshot()
        return [self._public_printer(p) for p in snap]

    def get_public(self, printer_id=None):
        """Return a single sanitized UI-facing printer descriptor (NEVER exposes access_code)."""
        return self._public_printer(self.get(printer_id))

    def get(self, printer_id=None):
        with self._config_lock:
            if printer_id:
                if printer_id not in self.by_id:
                    raise KeyError("unknown printer_id: %r" % printer_id)
                return self.by_id[printer_id]
            if self.printers:
                return self.printers[0]
        return default_printer_config()

    def _snapshot_printers_payload_locked(self):
        clean_printers = [
            {k: v for k, v in p.items() if not str(k).startswith("_")}
            for p in self.printers
            if not p.get("_synthesized_default")
        ]
        return json.dumps({"printers": clean_printers}, indent=2) + "\n"

    def _write_printers_payload(self, payload):
        """Atomically persist serialized printers config with 0o600 permissions (outside _config_lock)."""
        cfg_path = os.path.abspath(os.path.expanduser(self.config_path))
        parent = os.path.dirname(cfg_path) or "."
        os.makedirs(parent, exist_ok=True)
        tmp = _unique_tmp(cfg_path)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            platform_paths.atomic_replace(tmp, cfg_path)
            os.chmod(cfg_path, 0o600)
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            raise

    def _persist_printers_config(self):
        """Serialize current printers snapshot under _config_lock and write atomically under isolated _config_io_lock."""
        with self._config_io_lock:
            with self._config_lock:
                payload = self._snapshot_printers_payload_locked()
            self._write_printers_payload(payload)

    def _derive_unique_id_locked(self, name, model_key):
        base = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")
        if not base:
            base = re.sub(r"[^a-z0-9]+", "-", str(model_key or "printer").lower()).strip("-") or "printer"
        base = base[:56].rstrip("-") or "printer"
        cand = base
        idx = 2
        while cand in self.by_id:
            cand = "%s-%d" % (base, idx)
            idx += 1
        return cand

    def add_printer(self, payload):
        """Validate, add, and atomically persist (0o600) a printer derived from PRINTER_SPECS SSOT."""
        if not isinstance(payload, dict):
            raise ValueError("printer payload must be an object")
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ValueError("printer name is required")
        if len(name) > 80 or any(ord(ch) < 32 for ch in name):
            raise ValueError("printer name contains invalid characters or exceeds 80 chars")

        raw_model = str(payload.get("model") or "").strip()
        norm_model = normalize_printer_model(raw_model)
        if not norm_model or norm_model not in PRINTER_SPECS:
            raise ValueError("unsupported printer model: %r" % raw_model)

        ip = _validate_host_or_ip(payload.get("ip"))
        serial = str(payload.get("serial") or "").strip()
        if serial and not _SAFE_SERIAL_RE.fullmatch(serial):
            raise ValueError("invalid printer serial")
        access_code = str(payload.get("access_code") or "").strip()
        if access_code and (len(access_code) > 64 or any(ord(ch) < 32 for ch in access_code)):
            raise ValueError("invalid printer access code")

        raw_gw = _validate_http_url(payload.get("gateway_url"), "gateway_url")
        raw_bsgui_in = _validate_http_url(payload.get("bsgui_url"), "bsgui_url")

        spec = printer_capabilities_for_model(norm_model)
        caps = {k: v for k, v in spec.items() if k not in ("bed_mm", "max_z_mm", "exclude_mm")}
        caps["ams"] = bool(spec.get("default_ams_slots", 4) > 0)
        caps["preheat_soak"] = True

        with self._config_lock:
            raw_id = str(payload.get("id") or "").strip().lower()
            if raw_id:
                if not _SAFE_PRINTER_ID_RE.fullmatch(raw_id):
                    raise ValueError("invalid printer id: %r" % raw_id)
                if raw_id in self.by_id:
                    raise ValueError("printer id already exists: %r" % raw_id)
                pid = raw_id
            else:
                pid = self._derive_unique_id_locked(name, norm_model)

            next_num = max((int(p.get("printer_num") or 0) for p in self.printers), default=0) + 1
            is_lan = bool(ip and serial and access_code and not raw_gw)
            if raw_bsgui_in:
                bsgui_url = raw_bsgui_in
            elif is_lan:
                bsgui_url = ""
            else:
                bsgui_url = _default_bsgui_url()
            entry = {
                "id": pid,
                "name": name,
                "model": norm_model,
                "source": "manual",
                "plate_family": plate_family_for_model(norm_model),
                "camera_protocol": camera_protocol_for_model(norm_model),
                "asset": "printer-%s.svg" % norm_model.lower().replace("_", "-"),
                "printer_num": next_num,
                "bed_mm": [float(spec["bed_mm"][0]), float(spec["bed_mm"][1])],
                "max_z_mm": float(spec["max_z_mm"]),
                "exclude_mm": list(resolve_exclude_mm(spec.get("exclude_mm"))),
                "gateway_url": raw_gw,
                "bsgui_url": bsgui_url,
                "smart_plug_id": payload.get("smart_plug_id"),
                "shared_fs": False,
                "capabilities": caps,
            }
            if ip:
                entry["ip"] = ip
            if serial:
                entry["serial"] = serial
            if access_code:
                entry["access_code"] = access_code
            for port_key in ("mqtt_port", "ftps_port", "camera_port"):
                if payload.get(port_key) is not None:
                    pval = int(payload[port_key])
                    if not (1 <= pval <= 65535):
                        raise ValueError("invalid %s: %r" % (port_key, payload[port_key]))
                    entry[port_key] = pval

            validate_printer_config(entry)
            self.printers.append(entry)
            self.by_id[pid] = entry
            pub = self._public_printer(entry)
        self._persist_printers_config()
        return pub

    def remove_printer(self, printer_id):
        """Remove a printer by ID and atomically persist (0o600)."""
        pid = str(printer_id or "").strip()
        drop_workers = []
        old_lan = None
        with self._config_lock:
            if not pid or pid not in self.by_id:
                raise KeyError("unknown printer_id: %r" % printer_id)
            if str(self.by_id[pid].get("source") or "manual").strip().lower() == "cloud":
                raise ValueError("Cloud-synced printers are managed by your Bambu account and cannot be removed here")
            removed = self.by_id.pop(pid)
            self.printers = [p for p in self.printers if p["id"] != pid]
            self._last_status.pop(pid, None)
            self._plug_on_since.pop(pid, None)
            self._last_plug_state.pop(pid, None)
            drop_workers = self._camera_pool.evict_printer_collect(pid)
            with self._lan_clients_guard:
                old_lan = self._lan_clients.pop(pid, None)
            pub = self._public_printer(removed)
        # Persist config and close workers/LAN sockets outside _config_lock so config readers never stall
        self._persist_printers_config()
        self._camera_pool.stop_workers(drop_workers)
        if old_lan is not None:
            try:
                old_lan[1].close()
            except Exception:
                pass
        return pub

    def _read_ams_cache_disk(self):
        try:
            with open(self.ams_cache_path, encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _load_ams_cache(self):
        with self._ams_cache_lock:
            if self._ams_cache_mem is not None:
                return dict(self._ams_cache_mem)
        disk = self._read_ams_cache_disk()
        with self._ams_cache_lock:
            if self._ams_cache_mem is None:
                self._ams_cache_mem = dict(disk)
            return dict(self._ams_cache_mem)

    def _save_ams_cache(self, printer_id, trays):
        with self._ams_cache_lock:
            need_seed = self._ams_cache_mem is None
        if need_seed:
            disk = self._read_ams_cache_disk()
            with self._ams_cache_lock:
                if self._ams_cache_mem is None:
                    self._ams_cache_mem = dict(disk)
        with self._ams_cache_lock:
            self._ams_cache_mem[str(printer_id)] = {"trays": trays, "updated_at": time.time()}
        with self._ams_cache_io_lock:
            with self._ams_cache_lock:
                payload = json.dumps(self._ams_cache_mem, indent=2)
            os.makedirs(os.path.dirname(os.path.abspath(self.ams_cache_path)) or ".", exist_ok=True)
            tmp = _unique_tmp(self.ams_cache_path)
            try:
                with open(tmp, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                platform_paths.atomic_replace(tmp, self.ams_cache_path)
            except Exception:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
                raise

    def _parse_trays(self, status_payload):
        trays = []
        units = status_payload.get("ams") or []
        nozzle_rack = status_payload.get("nozzle_rack") or []
        has_regular_unit0 = any(
            int(u.get("id") or 0) == 0 and parse_ams_type(u) not in (6, 7)
            for u in units if isinstance(u, dict)
        )
        for unit in units:
            if not isinstance(unit, dict):
                continue
            try:
                unit_id = int(unit.get("id") or 0)
            except (TypeError, ValueError):
                continue
            ams_type = parse_ams_type(unit)
            ams_type_name = AMS_TYPE_NAMES.get(ams_type, "ams")
            for tr in unit.get("tray") or []:
                if not isinstance(tr, dict) or tr.get("exists") is False:
                    continue
                tid = tr.get("id")
                try:
                    tid_int = int(tid)
                except (TypeError, ValueError):
                    continue
                ttype = str(tr.get("tray_type") or "").strip()
                tcol = str(tr.get("tray_color") or "").strip()
                if not ttype and not tcol:
                    continue
                slot_label = format_ams_slot(unit_id, tid_int, ams_type=ams_type,
                                             has_regular_unit0=has_regular_unit0)
                sub = str(tr.get("tray_sub_brands") or ttype or ("Slot %s" % slot_label)).strip()
                rem_pct = tr.get("remain")
                tag_uid = str(tr.get("tag_uid") or "")
                is_rfid = bool(
                    (tag_uid and tag_uid not in ("0000000000000000", "0"))
                    or (isinstance(rem_pct, (int, float)) and rem_pct >= 0 and tr.get("tray_info_idx"))
                )
                in_hotend = None
                if ams_type == 6:  # AMS 3H (H3C): tray state 27 = loaded in hotend
                    try:
                        in_hotend = int(tr.get("state")) == 27
                    except (TypeError, ValueError):
                        in_hotend = None
                elif ams_type == 7:  # AMS 3P (P3C): nozzle_rack snow == (unit_id << 8) | tid
                    want_snow = (unit_id << 8) | tid_int
                    in_hotend = any(
                        isinstance(n, dict) and str(n.get("snow", "")).isdigit() and int(n["snow"]) == want_snow
                        for n in nozzle_rack
                    )
                entry = {
                    "slot": slot_label,
                    "unit_id": unit_id,
                    "tray_id": tid_int,
                    "ams_type": ams_type_name,
                    "name": sub,
                    "material": ttype or "PLA",
                    "color_hex": filaments.normalize_hex(tcol[:6]),
                    "remain_pct": rem_pct,
                    "remain_g": filaments.remain_pct_to_grams(rem_pct),
                    "is_rfid": is_rfid,
                    "tray_info_idx": str(tr.get("tray_info_idx") or ""),
                }
                if in_hotend is not None:
                    entry["in_hotend"] = in_hotend
                trays.append(entry)
        return trays

    def get_plug_info(self, printer):
        plug_id = printer.get("smart_plug_id")
        if plug_id is None or not printer.get("gateway_url"):
            return {"state": None, "power_w": None, "reachable": False}
        try:
            code, data = self.http.request_json(
                "GET", "%s/api/v1/smart-plugs/%s/status" % (printer["gateway_url"], plug_id), timeout=5.0
            )
            if 200 <= code < 300 and isinstance(data, dict):
                st = data.get("state")
                pw = data.get("power_w") if data.get("power_w") is not None else data.get("power")
                return {
                    "state": str(st).upper() if st else None,
                    "power_w": float(pw) if isinstance(pw, (int, float)) else None,
                    "reachable": bool(data.get("reachable", st is not None)),
                }
        except AdapterError:
            pass
        return {"state": None, "power_w": None, "reachable": False}

    def get_plug_state(self, printer):
        info = DirectPlugAdapter.status(printer, gateway_plug_fn=self.get_plug_info)
        return info.get("state")

    def set_plug(self, printer, on):
        pid = printer["id"]
        if str(printer.get("plug_backend") or "").strip().lower() in ("shelly_gen2", "shelly_gen1"):
            res = DirectPlugAdapter.set_power(printer, on)
        else:
            plug_id = printer.get("smart_plug_id")
            if plug_id is None or not printer.get("gateway_url"):
                raise AdapterError("printer %r has no smart plug configured" % pid)
            action = "on" if on else "off"
            code, data = self.http.request_json(
                "POST",
                "%s/api/v1/smart-plugs/%s/control" % (printer["gateway_url"], plug_id),
                body={"action": action},
                timeout=10.0,
            )
            if not (200 <= code < 300) or (isinstance(data, dict) and data.get("ok") is False):
                raise AdapterError("smart plug %s failed (%s): %s" % (action, code, data))
            res = {"ok": True, "action": action, "response": data}
        if on:
            self._plug_on_since[pid] = time.time()
            self._last_plug_state[pid] = "ON"
        else:
            self._plug_on_since.pop(pid, None)
            self._last_plug_state[pid] = "OFF"
        self._last_status.pop(pid, None)
        return res

    def get_queue(self, printer):
        if not printer.get("gateway_url"):
            return []
        try:
            code, data = self.http.request_json("GET", "%s/api/v1/queue" % printer["gateway_url"], timeout=5.0)
            if 200 <= code < 300 and isinstance(data, list):
                return data
        except AdapterError:
            pass
        return []

    def resolve_gateway_printer_num(self, printer):
        """Resolve gateway printer_num against the active fleet, failing closed on shared gateways."""
        with self._config_lock:
            fleet = list(self.printers)
        return resolve_gateway_printer_num(printer, all_printers=fleet)

    def get_status(self, printer, include_plug=True, overrides=None):
        """Fetch live printer status + AMS trays (falling back to cached AMS when offline)."""
        live = None
        gateway_error = None
        if printer.get("gateway_url"):
            try:
                pnum = self.resolve_gateway_printer_num(printer)
            except AdapterError as e:
                gateway_error = "missing printer_num on shared gateway" if "missing explicit printer_num" in str(e) else str(e)
            else:
                try:
                    code, data = self.http.request_json(
                        "GET", "%s/api/v1/printers/%d/status" % (printer["gateway_url"], pnum), timeout=6.0
                    )
                    if 200 <= code < 300 and isinstance(data, dict):
                        live = data
                    else:
                        gateway_error = "HTTP %s" % code
                except AdapterError as e:
                    gateway_error = str(e)
        elif self._is_direct_lan(printer):
            try:
                live = self._get_lan_client(printer).get_status()
                if not live.get("connected") and live.get("lan_error"):
                    gateway_error = live.get("lan_error")
            except Exception as e:
                gateway_error = str(e)
        elif self._is_cloud_mqtt(printer):
            try:
                serial = str(printer.get("serial") or "").strip()
                hub = self._get_cloud_hub()
                self._sync_cloud_hub_devices()
                live = hub.get_status(serial, model=printer.get("model") or "P1S")
                if not live.get("connected") and live.get("cloud_error"):
                    gateway_error = live.get("cloud_error")
            except Exception as e:
                gateway_error = str(e)

        connected = bool(live and live.get("connected"))
        has_direct_plug = str(printer.get("plug_backend") or "").strip().lower() in ("shelly_gen2", "shelly_gen1")
        has_plug = has_direct_plug or (printer.get("smart_plug_id") is not None)
        plug_power_w = None
        plug_backend = str(printer.get("plug_backend") or ("gateway" if printer.get("smart_plug_id") is not None else "none"))
        # Always check live smart-plug state when include_plug=True: Bambu Cloud MQTT retains
        # the last "connected: true / IDLE" report for several minutes after mains power is cut.
        if not include_plug or not has_plug:
            plug_state = None
        elif has_direct_plug:
            pinfo = DirectPlugAdapter.status(printer, gateway_plug_fn=self.get_plug_info)
            plug_state = pinfo.get("state") or ("ON" if connected else None)
            plug_power_w = pinfo.get("power_w")
        else:
            pinfo = self.get_plug_info(printer)
            plug_state = pinfo.get("state") or ("ON" if connected else None)
            plug_power_w = pinfo.get("power_w")
        pid = printer["id"]
        now_ts = time.time()
        if plug_state == "OFF":
            self._last_plug_state[pid] = "OFF"
            self._plug_on_since.pop(pid, None)
        elif plug_state == "ON":
            if self._last_plug_state.get(pid) == "OFF":
                self._plug_on_since[pid] = now_ts
            self._last_plug_state[pid] = "ON"

        plug_on_ts = self._plug_on_since.get(pid)
        effective_plug_state = "ON" if (not include_plug and plug_on_ts is not None) else plug_state
        reconciled = reconcile_power_and_cloud_status(
            live, effective_plug_state, plug_on_since=plug_on_ts, now=now_ts
        )
        connected = reconciled["connected"]
        if (
            connected
            and not reconciled["stale_pre_wake"]
            and plug_on_ts is not None
            and (live or {}).get("status_age_s") is not None
        ):
            self._plug_on_since.pop(pid, None)
        state = reconciled["state"]
        temps = (live or {}).get("temperatures") or {}
        busy = reconciled["busy"]
        stale_pre_wake = reconciled["stale_pre_wake"]
        ams_scanning = reconciled["ams_scanning"]
        plug_state = reconciled["plug_state"]
        ams_units_raw = (live or {}).get("ams") or []
        if printer.get("gateway_url") and ams_units_raw and any(u.get("info") is None for u in ams_units_raw if isinstance(u, dict)):
            try:
                raw_cloud = cloud_status_store.read_raw_status()
                cloud_dev = str((raw_cloud or {}).get("device_id") or "").strip()
                pr_serial = str(printer.get("serial") or "").strip()
                with self._config_lock:
                    n_printers = len(self.printers)
                # Only enrich from local cloud-status.json when device_id matches serial,
                # or (when serial is omitted) on a single-printer / explicit primary config.
                same_dev = (
                    bool(cloud_dev and pr_serial and cloud_dev == pr_serial)
                    or (not pr_serial and (n_printers == 1 or bool(printer.get("primary") or printer.get("is_primary"))))
                )
                raw_ams = ((((raw_cloud or {}).get("print") or {}).get("ams") or {}).get("ams") or []) if same_dev else []
                info_by_id = {}
                for ru in raw_ams:
                    if isinstance(ru, dict) and ru.get("info") is not None:
                        try:
                            info_by_id[int(ru.get("id"))] = ru.get("info")
                        except (TypeError, ValueError):
                            pass
                if info_by_id:
                    ams_units_raw = [
                        ({**u, "info": info_by_id[int(u.get("id") or 0)]}
                         if isinstance(u, dict) and u.get("info") is None and int(u.get("id") or 0) in info_by_id
                         else u)
                        for u in ams_units_raw
                    ]
            except Exception:
                pass
        ams_units = []
        for u in ams_units_raw:
            atype = parse_ams_type(u)
            max_dry_c = ams_unit_max_dry_temp_c(u)
            ams_units.append({
                "id": int(u.get("id") or 0),
                "ams_type": atype,
                "ams_type_name": AMS_TYPE_NAMES.get(atype, "ams"),
                "can_dry": max_dry_c > 0,
                "max_dry_temp_c": max_dry_c,
                "rotates_tray": atype in AMS_DRYING_ROTATES_TRAY,
                "is_rack": atype in (6, 7),
                "is_manual_assist": atype == 7,
                "humidity_pct": u.get("humidity_pct"),
                "humidity_level": u.get("humidity_level"),
                "temp": u.get("temp"),
                "dry_time": int(u.get("dry_time") or 0),
            })
        drying = bool((live or {}).get("drying") or any(u["dry_time"] > 0 for u in ams_units))

        raw_trays = self._parse_trays(live) if (live and connected) else []
        raw_live_by_slot = {str(t["slot"]).upper(): str(t.get("material") or "").strip().upper() for t in raw_trays}
        ams_online = bool(connected and len(raw_trays) > 0)
        cached = False
        if ams_online:
            self._save_ams_cache(printer["id"], raw_trays)
        else:
            c = self._load_ams_cache().get(str(printer["id"])) or {}
            if c.get("trays"):
                raw_trays = c["trays"]
                cached = True

        merged_trays = filaments.apply_ams_overrides(raw_trays, printer["id"], overrides=overrides)
        for mt in merged_trays:
            sl = str(mt.get("slot") or "").upper()
            if sl in raw_live_by_slot:
                mt["raw_live_material"] = raw_live_by_slot[sl]

        vt_raw = (live or {}).get("vt_tray") if connected else None
        ext_tray = None
        if isinstance(vt_raw, dict) and (vt_raw.get("tray_type") or vt_raw.get("tray_color")):
            ext_tray = {
                "slot": "EXT",
                "name": str(vt_raw.get("tray_sub_brands") or vt_raw.get("tray_type") or "External").strip(),
                "material": str(vt_raw.get("tray_type") or "PLA").strip(),
                "color_hex": filaments.normalize_hex(str(vt_raw.get("tray_color") or "888888")[:6]),
            }

        def _opt_float(val):
            try:
                return float(val) if val is not None else None
            except (TypeError, ValueError):
                return None

        stg_cur = (live or {}).get("stg_cur") if connected else None
        stage_label = None
        if stg_cur is not None:
            try:
                stage_label = STAGE_NAMES.get(int(stg_cur))
            except (TypeError, ValueError):
                stage_label = None
        if state == "RUNNING" and (stage_label in (None, "Idle")):
            stage_label = "Printing"
        elif state in ("PAUSE", "PAUSED") and not stage_label:
            stage_label = "Paused"
        elif state == "FINISH":
            stage_label = "Finished"
        elif state == "FAILED":
            stage_label = "Failed"

        tray_now = (live or {}).get("tray_now") if connected else None
        active_slot = format_tray_now(tray_now, ams_units=ams_units_raw)

        model_caps = printer_capabilities_for_model(printer.get("model"))
        pr_caps = printer.get("capabilities") or {}
        has_chamber_sensor = bool(pr_caps.get("chamber_sensor", model_caps.get("chamber_sensor", True)))
        has_chamber_heater = bool(pr_caps.get("chamber_heater", model_caps.get("chamber_heater", False)))
        sc = sidecar_sensors.read_printer_sidecar_sensors(printer)
        sc_bindings = sc.get("bindings") or {}
        chamber_val = _opt_float(temps.get("chamber")) if (connected and has_chamber_sensor) else None
        chamber_source = "native" if chamber_val is not None else None
        if chamber_val is None and sc_bindings.get("chamber_temp") is not None:
            chamber_val = sc_bindings["chamber_temp"]
            chamber_source = "sidecar"
        if plug_power_w is None and sc_bindings.get("plug_power_w") is not None:
            plug_power_w = sc_bindings["plug_power_w"]
        res = {
            "printer_id": printer["id"],
            "name": printer["name"],
            "model": printer.get("model") or "P1S",
            "connected": connected,
            "online": reconciled["online"],
            "stale_pre_wake": stale_pre_wake,
            "state": state,
            "subtask_name": str((live or {}).get("subtask_name") or "").strip() if connected else "",
            "stg_cur": stg_cur,
            "stage_label": stage_label,
            "progress": _opt_float((live or {}).get("progress")) if connected else None,
            "remaining_min": _opt_float((live or {}).get("remaining_time")) if connected else None,
            "layer_num": (live or {}).get("layer_num") if connected else None,
            "total_layers": (live or {}).get("total_layers") if connected else None,
            "busy": busy,
            "drying": drying,
            "ams_dry_transport": (
                "lan_mqtt" if self._is_direct_lan(printer)
                else ("cloud_mqtt" if self._is_cloud_mqtt(printer) else "unsupported")
            ),
            "can_bed_dry": bool(
                drying_gcode.supports_bed_drying(printer.get("model"))
                and (self._is_direct_lan(printer) or _effective_bsgui_url(printer))
            ),
            "plug_state": plug_state,
            "plug_power_w": plug_power_w,
            "plug_backend": plug_backend,
            "chamber_light": bool((live or {}).get("chamber_light")) if connected else False,
            "speed_level": (live or {}).get("speed_level") if connected else None,
            "speed_pct": (live or {}).get("speed_pct") if connected else None,
            "tray_now": tray_now,
            "active_slot": active_slot,
            "ams_status_main": (live or {}).get("ams_status_main") if connected else None,
            "ams_scanning": ams_scanning,
            "ams_units": ams_units,
            "ext_tray": ext_tray,
            "active_nozzle": (live or {}).get("active_nozzle") if connected else None,
            "nozzle_rack": ((live or {}).get("nozzle_rack") or []) if connected else [],
            "cameras": printer_cameras(printer, live if connected else None),
            "temperatures": {
                "bed": _opt_float(temps.get("bed")) if connected else None,
                "bed_target": _opt_float(temps.get("bed_target")) if connected else None,
                "nozzle": _opt_float(temps.get("nozzle")) if connected else None,
                "nozzle_target": _opt_float(temps.get("nozzle_target")) if connected else None,
                "nozzle_right": _opt_float(temps.get("nozzle_right")) if connected else None,
                "nozzle_right_target": _opt_float(temps.get("nozzle_right_target")) if connected else None,
                "chamber": chamber_val,
                "chamber_target": _opt_float(temps.get("chamber_target")) if (connected and has_chamber_heater) else None,
                "chamber_source": chamber_source,
            },
            "sidecar_sensors": sc["readings"],
            "fans": {
                "part": _opt_float(((live or {}).get("fans") or {}).get("part")) if connected else None,
                "aux": _opt_float(((live or {}).get("fans") or {}).get("aux")) if connected else None,
                "chamber": _opt_float(((live or {}).get("fans") or {}).get("chamber")) if connected else None,
            },
            "ams_online": ams_online,
            "ams_cached": cached,
            "trays": merged_trays,
            "hms_errors": (live or {}).get("hms_errors") or [],
            "print_error": (live or {}).get("print_error") or 0,
            "wifi_signal": (live or {}).get("wifi_signal") if connected else None,
            "current_archive_id": (live or {}).get("current_archive_id") if connected else None,
            "gateway_error": gateway_error,
            "status_age_s": (live or {}).get("status_age_s"),
            "status_pending": False,
        }
        if include_plug:
            self._last_status[pid] = (time.time(), dict(res))
        return res

    def refresh_status_async(self, printer):
        """Kick off a deduped background live status + plug refresh so UI endpoints never block on gateway I/O."""
        pid = printer["id"]
        with self._refresh_lock:
            if pid in self._refreshing:
                return False
            self._refreshing.add(pid)

        def _bg():
            try:
                self.get_status(printer, include_plug=True)
            except Exception:
                pass
            finally:
                with self._refresh_lock:
                    self._refreshing.discard(pid)

        threading.Thread(target=_bg, daemon=True).start()
        return True

    def get_status_cached(self, printer, max_age_s=4.0, overrides=None):
        """Instant non-blocking status: returns cached status immediately and triggers async refresh when stale."""
        pid = printer["id"]
        hit = self._last_status.get(pid)
        if hit is not None:
            ts, cached_st = hit
            stale = (time.time() - ts) > max_age_s
            if stale:
                self.refresh_status_async(printer)
            out = dict(cached_st)
            out["trays"] = filaments.apply_ams_overrides(out.get("trays") or [], pid, overrides=overrides)
            out.setdefault("online", bool(out.get("connected")))
            out.setdefault("stale_pre_wake", False)
            out.setdefault("ams_scanning", False)
            out.setdefault("sidecar_sensors", [])
            # Warm cache already has a real printer reading; never blank the UI back to "Checking…"
            # during quiet background refreshes — use status_refreshing instead.
            out["status_pending"] = False
            out["status_refreshing"] = bool(stale or (pid in self._refreshing))
            return out
        self.refresh_status_async(printer)
        c = self._load_ams_cache().get(str(pid)) or {}
        raw_trays = c.get("trays") or []
        merged_trays = filaments.apply_ams_overrides(raw_trays, pid, overrides=overrides)
        return {
            "printer_id": pid,
            "name": printer["name"],
            "model": printer.get("model") or "P1S",
            "connected": False,
            "online": False,
            "stale_pre_wake": False,
            "state": "CHECKING",
            "subtask_name": "",
            "stg_cur": None,
            "stage_label": None,
            "progress": None,
            "remaining_min": None,
            "layer_num": None,
            "total_layers": None,
            "busy": False,
            "drying": False,
            "plug_state": self._last_plug_state.get(pid),
            "plug_power_w": None,
            "plug_backend": str(printer.get("plug_backend") or ("gateway" if printer.get("smart_plug_id") is not None else "none")),
            "chamber_light": False,
            "speed_level": None,
            "speed_pct": None,
            "tray_now": None,
            "active_slot": None,
            "ams_status_main": None,
            "ams_scanning": False,
            "ams_units": [],
            "ext_tray": None,
            "temperatures": {
                "bed": None,
                "bed_target": None,
                "nozzle": None,
                "nozzle_target": None,
                "chamber": None,
                "chamber_source": None,
            },
            "sidecar_sensors": [],
            "fans": {"part": None, "aux": None, "chamber": None},
            "ams_online": False,
            "ams_cached": bool(merged_trays),
            "trays": merged_trays,
            "hms_errors": [],
            "print_error": 0,
            "wifi_signal": None,
            "current_archive_id": None,
            "gateway_error": None,
            "status_age_s": None,
            "status_pending": True,
        }

    def control_print(self, printer, action):
        act = str(action or "").strip().lower()
        if act not in ("pause", "resume", "stop"):
            raise ValueError("invalid print action: %r" % action)
        eff_bsgui = _effective_bsgui_url(printer)
        mqtt = self._get_mqtt_client(printer)
        if mqtt is not None:
            try:
                res = mqtt.control_print(act)
                return {"ok": True, "action": act, "response": res}
            except cloud_lan.LanPrinterError as e:
                raise AdapterError("print %s failed: %s" % (act, e))
            except cloud_bambu.CloudPrinterError as e:
                if not eff_bsgui:
                    raise AdapterError("print %s failed: %s" % (act, e))
        gw_url = str((printer or {}).get("gateway_url") or "").strip().rstrip("/")
        if gw_url:
            pnum = self.resolve_gateway_printer_num(printer)
            code, data = self.http.request_json(
                "POST", "%s/api/v1/printers/%d/print/%s" % (gw_url, pnum, act), body={}, timeout=30.0
            )
            if not (200 <= code < 300):
                raise AdapterError("print %s failed (%s): %s" % (act, code, data))
            return {"ok": True, "action": act, "response": data}
        if eff_bsgui:
            bs_args = {}
            if printer.get("name"):
                bs_args["printer_name"] = printer["name"]
            if printer.get("model"):
                bs_args["printer_model"] = printer["model"]
            code, data = self.http.request_json(
                "POST",
                "%s/action" % eff_bsgui,
                body={"cmd": act, "args": bs_args},
                timeout=30.0,
            )
            if not (200 <= code < 300) or (isinstance(data, dict) and data.get("ok") is False):
                raise AdapterError("print %s failed (%s): %s" % (act, code, data))
            return {"ok": True, "action": act, "response": data}
        raise AdapterError("print %s requires direct LAN, Bambu Cloud MQTT, gateway_url, or bsgui_url" % act)

    def set_light(self, printer, on):
        mqtt = self._get_mqtt_client(printer)
        if mqtt is not None:
            try:
                res = mqtt.set_light(bool(on))
                return {"ok": True, "on": bool(on), "response": res}
            except (cloud_lan.LanPrinterError, cloud_bambu.CloudPrinterError) as e:
                raise AdapterError("set_light failed: %s" % e)
        if not printer.get("gateway_url"):
            raise AdapterError("set_light requires direct LAN, Bambu Cloud MQTT, or gateway connection")
        pnum = self.resolve_gateway_printer_num(printer)
        code, data = self.http.request_json(
            "POST", "%s/api/v1/printers/%d/light" % (printer["gateway_url"], pnum), body={"on": bool(on)}, timeout=20.0
        )
        if not (200 <= code < 300):
            raise AdapterError("set_light failed (%s): %s" % (code, data))
        return {"ok": True, "on": bool(on), "response": data}

    @staticmethod
    def _validate_target_temp(target_c, min_on, max_c):
        if isinstance(target_c, bool):
            raise ValueError("temperature target must be numeric")
        val = float(target_c)
        if not math.isfinite(val):
            raise ValueError("temperature target must be finite")
        if val < 0:
            raise ValueError("temperature target must be >= 0")
        t = int(round(val))
        if t == 0:
            return 0
        if val < min_on or t < min_on:
            raise ValueError("temperature target %r is below minimum %dC (use 0 to turn off)" % (target_c, min_on))
        return min(max_c, t)

    def set_nozzle_temp(self, printer, target_c, nozzle=None):
        model_caps = printer_capabilities_for_model((printer or {}).get("model"))
        caps = {**model_caps, **((printer or {}).get("capabilities") or {})}
        max_c = int(caps.get("max_nozzle_temp_c") or 300)
        noz_key = None
        if nozzle is not None:
            raw_noz = str(nozzle).strip().lower()
            if raw_noz in ("right", "1", "r"):
                if int(caps.get("nozzle_count") or 1) < 2:
                    raise ValueError("printer does not have a right nozzle")
                noz_key = "right"
            elif raw_noz in ("left", "0", "l"):
                noz_key = "left"
            else:
                raise ValueError("invalid nozzle selector: %r" % (nozzle,))
        t = self._validate_target_temp(target_c, 40, max_c)
        mqtt = self._get_mqtt_client(printer)
        if mqtt is not None:
            try:
                data = mqtt.set_nozzle_temp(t, nozzle=noz_key)
                res = {"ok": True, "target": t, "response": data}
                if noz_key is not None:
                    res["nozzle"] = noz_key
                return res
            except (cloud_lan.LanPrinterError, cloud_bambu.CloudPrinterError) as e:
                raise AdapterError("set_nozzle_temp(%d) failed: %s" % (t, e))
        if not printer.get("gateway_url"):
            raise AdapterError("set_nozzle_temp requires direct LAN, Bambu Cloud MQTT, or gateway connection")
        pnum = self.resolve_gateway_printer_num(printer)
        body = {"target": t}
        if noz_key is not None:
            body["nozzle"] = noz_key
        code, data = self.http.request_json(
            "POST",
            "%s/api/v1/printers/%d/temperature/nozzle" % (printer["gateway_url"], pnum),
            body=body,
            timeout=30.0,
        )
        if not (200 <= code < 300):
            raise AdapterError("set_nozzle_temp(%d) failed (%s): %s" % (t, code, data))
        res = {"ok": True, "target": t, "response": data}
        if noz_key is not None:
            res["nozzle"] = noz_key
        return res

    def set_chamber_temp(self, printer, target_c):
        model_caps = printer_capabilities_for_model((printer or {}).get("model"))
        caps = {**model_caps, **((printer or {}).get("capabilities") or {})}
        max_c = int(caps.get("chamber_temp_max_c") or 0)
        if not caps.get("chamber_heater") or max_c <= 0:
            raise ValueError("printer does not have an active chamber heater")
        t = self._validate_target_temp(target_c, 30, max_c)
        mqtt = self._get_mqtt_client(printer)
        if mqtt is not None:
            try:
                data = mqtt.set_chamber_temp(t)
                return {"ok": True, "target": t, "response": data}
            except (cloud_lan.LanPrinterError, cloud_bambu.CloudPrinterError) as e:
                raise AdapterError("set_chamber_temp(%d) failed: %s" % (t, e))
        if not printer.get("gateway_url"):
            raise AdapterError("set_chamber_temp requires direct LAN, Bambu Cloud MQTT, or gateway connection")
        pnum = self.resolve_gateway_printer_num(printer)
        code, data = self.http.request_json(
            "POST",
            "%s/api/v1/printers/%d/temperature/chamber" % (printer["gateway_url"], pnum),
            body={"target": t},
            timeout=30.0,
        )
        if not (200 <= code < 300):
            raise AdapterError("set_chamber_temp(%d) failed (%s): %s" % (t, code, data))
        return {"ok": True, "target": t, "response": data}

    def set_speed(self, printer, level):
        lvl = int(level)
        if lvl not in (1, 2, 3, 4):
            raise ValueError("invalid speed level %r (expected 1..4)" % level)
        name = SPEED_LEVEL_LABELS[lvl][0].lower()
        eff_bsgui = _effective_bsgui_url(printer)
        mqtt = self._get_mqtt_client(printer)
        if mqtt is not None and (self._is_cloud_mqtt(printer) or not eff_bsgui):
            try:
                data = mqtt.set_speed(lvl)
                return {"ok": True, "level": lvl, "name": name, "response": data}
            except cloud_lan.LanPrinterError as e:
                raise AdapterError("set_speed(%s) failed: %s" % (name, e))
            except cloud_bambu.CloudPrinterError as e:
                if not eff_bsgui:
                    raise AdapterError("set_speed(%s) failed: %s" % (name, e))
        if not eff_bsgui:
            raise AdapterError("bsgui_url not configured for speed control")
        bs_args = {"level": name}
        if printer.get("name"):
            bs_args["printer_name"] = printer["name"]
        if printer.get("model"):
            bs_args["printer_model"] = printer["model"]
        code, data = self.http.request_json(
            "POST",
            "%s/action" % eff_bsgui,
            body={"cmd": "speed", "args": bs_args},
            timeout=30.0,
        )
        if not (200 <= code < 300) or (isinstance(data, dict) and data.get("ok") is False):
            raise AdapterError("set_speed(%s) failed (%s): %s" % (name, code, data))
        return {"ok": True, "level": lvl, "name": name, "response": data}

    def _require_not_busy(self, printer, op_name):
        st = self.get_status(printer, include_plug=False)
        if not st.get("connected"):
            raise AdapterError("%s unavailable: printer is offline" % op_name)
        if st.get("busy"):
            raise PrinterBusyError("%s is blocked while printer is busy (%s)" % (op_name, st.get("state")))
        return st

    def set_fan(self, printer, which, pct):
        key = str(which or "").strip().lower()
        if key not in ("part", "aux", "chamber"):
            raise ValueError("invalid fan channel: %r" % which)
        val = max(0.0, min(100.0, float(pct)))
        mqtt = self._get_mqtt_client(printer)
        if mqtt is not None:
            try:
                data = mqtt.set_fan(key, val)
                return {"ok": True, "fan": key, "pct": round(val, 1), "response": data}
            except (cloud_lan.LanPrinterError, cloud_bambu.CloudPrinterError) as e:
                raise AdapterError("set_fan(%s) failed: %s" % (key, e))
        if printer.get("gateway_url"):
            pnum = self.resolve_gateway_printer_num(printer)
            fan_map = {"part": 1, "aux": 2, "chamber": 3}
            pwm = max(0, min(255, int(round(val / 100.0 * 255.0))))
            code, data = self.http.request_json(
                "POST",
                "%s/api/v1/printers/%d/gcode" % (printer["gateway_url"], pnum),
                body={"gcode": "M106 P%d S%d" % (fan_map[key], pwm)},
                timeout=20.0,
            )
            if not (200 <= code < 300):
                raise AdapterError("set_fan(%s) failed (%s): %s" % (key, code, data))
            return {"ok": True, "fan": key, "pct": round(val, 1), "response": data}
        raise AdapterError("fan control requires direct LAN, Bambu Cloud MQTT, or gateway connection")

    def home_axes(self, printer, axes="XYZ"):
        self._require_not_busy(printer, "home")
        mqtt = self._get_mqtt_client(printer)
        if mqtt is not None:
            try:
                data = mqtt.home(axes)
                return {"ok": True, "axes": data["axes"], "response": data}
            except (cloud_lan.LanPrinterError, cloud_bambu.CloudPrinterError) as e:
                raise AdapterError("home failed: %s" % e)
        raise AdapterError("homing requires direct LAN or Bambu Cloud MQTT connection")

    def jog_axis(self, printer, axis, delta_mm):
        self._require_not_busy(printer, "jog")
        mqtt = self._get_mqtt_client(printer)
        if mqtt is not None:
            try:
                data = mqtt.jog(axis, delta_mm)
                return {"ok": True, "axis": data["axis"], "delta_mm": data["delta_mm"], "response": data}
            except (cloud_lan.LanPrinterError, cloud_bambu.CloudPrinterError) as e:
                raise AdapterError("jog failed: %s" % e)
        raise AdapterError("axis jog requires direct LAN or Bambu Cloud MQTT connection")

    def extrude_filament(self, printer, delta_mm):
        st = self._require_not_busy(printer, "extrude")
        noz = (st.get("temperatures") or {}).get("nozzle")
        if noz is None or float(noz) < 170.0:
            raise ValueError(
                "Cold extrusion blocked: heat nozzle to at least 170°C first (currently %s°C)"
                % (int(round(noz)) if noz is not None else "?")
            )
        mqtt = self._get_mqtt_client(printer)
        if mqtt is not None:
            try:
                data = mqtt.extrude(delta_mm)
                return {"ok": True, "delta_mm": data["delta_mm"], "response": data}
            except (cloud_lan.LanPrinterError, cloud_bambu.CloudPrinterError) as e:
                raise AdapterError("extrude failed: %s" % e)
        raise AdapterError("extruder control requires direct LAN or Bambu Cloud MQTT connection")

    def ams_load_slots(self, printer, slots, is_load=True):
        """Load or unload one or multiple AMS/rack slots via Bambu LAN or Cloud MQTT."""
        st = self._require_not_busy(printer, "filament load" if is_load else "filament unload")
        mqtt = self._get_mqtt_client(printer)
        if mqtt is None:
            raise AdapterError("filament load/unload requires direct LAN or Bambu Cloud MQTT connection")
        raw_live = mqtt.get_status()
        ams_units_raw = (raw_live or {}).get("ams") or []
        slot_list = [slots] if isinstance(slots, str) else list(slots or ())
        if not slot_list and not is_load:
            try:
                data = mqtt.ams_unload()
                return {"ok": True, "is_load": False, "slots": [], "response": data}
            except (cloud_lan.LanPrinterError, cloud_bambu.CloudPrinterError) as e:
                raise AdapterError("ams_unload failed: %s" % e)
        if not slot_list:
            raise ValueError("select at least one filament slot")

        resolved = []
        any_rack = False
        for s in slot_list:
            norm = normalize_bsgui_slot(s)
            uid, tid = parse_ams_slot(norm, ams_units=ams_units_raw)
            if uid in (AMS3H_UNIT_ID, AMS3P_UNIT_ID):
                any_rack = True
            resolved.append((uid, tid, norm))

        try:
            if len(resolved) > 1 or any_rack:
                data = mqtt.ams_batch_change([(u, t) for u, t, _ in resolved], is_load=bool(is_load))
            elif is_load:
                u, t, _ = resolved[0]
                noz = (st.get("temperatures") or {}).get("nozzle") or 200
                data = mqtt.ams_load(u, t, target_temp=220, curr_temp=int(round(noz)), is_rack=False)
            else:
                u, t, _ = resolved[0]
                data = mqtt.ams_unload(u, t, is_rack=False)
            return {
                "ok": True,
                "is_load": bool(is_load),
                "slots": [norm for _, _, norm in resolved],
                "response": data,
            }
        except (cloud_lan.LanPrinterError, cloud_bambu.CloudPrinterError) as e:
            raise AdapterError("AMS %s failed: %s" % ("load" if is_load else "unload", e))

    def ams_control(self, printer, param):
        mqtt = self._get_mqtt_client(printer)
        if mqtt is None:
            raise AdapterError("AMS control requires direct LAN or Bambu Cloud MQTT connection")
        try:
            data = mqtt.ams_control(param)
            return {"ok": True, "param": data["param"], "response": data}
        except (cloud_lan.LanPrinterError, cloud_bambu.CloudPrinterError) as e:
            raise AdapterError("ams_control(%s) failed: %s" % (param, e))

    def _dispatch_drying_3mf(self, printer, *, mode, temp_c, duration_h, start=True, ams_id=0, fan_pct=40, max_temp_c=None, dry_run=False):
        """Generate a minimal zero-extrusion drying `.gcode.3mf` and dispatch via LAN or bsgui."""
        dry_dir = os.path.join(tempfile.gettempdir(), "bambuild-drying")
        os.makedirs(dry_dir, exist_ok=True)
        pid_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", str((printer or {}).get("id") or "printer")).strip("_") or "printer"
        fname = "dry_%s_%s_%s.gcode.3mf" % (
            "bed" if mode == "bed_dry" else "ams",
            pid_slug,
            uuid.uuid4().hex[:8],
        )
        out_path = os.path.join(dry_dir, fname)
        pkg = drying_gcode.build_drying_3mf(
            out_path,
            mode=mode,
            printer_model=printer.get("model") or "P1S",
            temp_c=temp_c,
            duration_h=duration_h,
            start=start,
            ams_id=ams_id,
            fan_pct=fan_pct,
            max_temp_c=max_temp_c,
        )
        resp = self.send_print(
            printer,
            pkg["file"],
            plate_num=1,
            mapping_slots=[],
            bed_leveling=False,
            timelapse=False,
            pre_sliced=True,
            dry_run=bool(dry_run),
        )
        return pkg, resp

    def ams_dry(self, printer, ams_id, start=True, temp_c=55, duration_h=8, rotate_tray=False, dry_run=False):
        st = self._require_not_busy(printer, "AMS drying")
        mqtt = self._get_mqtt_client(printer)
        if mqtt is None:
            raise AdapterError("AMS remote drying requires direct LAN or Bambu Cloud MQTT connection")
        method = "lan_mqtt" if self._is_direct_lan(printer) else "cloud_mqtt"
        uid = drying_gcode.validate_int_range(ams_id, "ams_id", min_val=0, max_val=255)
        unit = next((u for u in (st.get("ams_units") or ()) if int(u.get("id", -1)) == uid), None)
        if unit is None:
            raise ValueError("AMS unit %d not found on printer" % uid)
        max_c = int(unit.get("max_dry_temp_c") or 0)
        if max_c <= 0:
            raise ValueError("AMS unit %d (%s) does not support active drying" % (uid, unit.get("ams_type_name") or "ams"))
        if start:
            eff_temp = drying_gcode.validate_int_range(temp_c, "temp_c", min_val=40, max_val=max_c, default=55)
            eff_dur = drying_gcode.validate_int_range(duration_h, "duration_h", min_val=1, max_val=48, default=8)
            eff_rot = bool(rotate_tray and unit.get("rotates_tray"))
        else:
            eff_temp = 0
            eff_dur = 0
            eff_rot = False
        if dry_run:
            return {
                "ok": True, "method": method, "dry_run": True,
                "ams_id": uid, "drying": bool(start), "temp_c": eff_temp, "duration_h": eff_dur,
            }
        try:
            data = mqtt.ams_drying(
                uid, start=bool(start), temp_c=eff_temp, duration_h=eff_dur, rotate_tray=eff_rot,
            )
            return {
                "ok": True, "method": method,
                "ams_id": uid, "drying": bool(start), "temp_c": eff_temp, "duration_h": eff_dur, "response": data,
            }
        except (cloud_lan.LanPrinterError, cloud_bambu.CloudPrinterError) as e:
            raise AdapterError("AMS drying failed: %s" % e)

    @staticmethod
    def _is_active_bed_drying_job(st):
        if not isinstance(st, dict):
            return False
        sub = str(st.get("subtask_name") or "").strip().lower()
        return any(tok in sub for tok in ("dry_bed", "bed_dry", "bed dry", "filament drying", "filament_drying"))

    def bed_dry(self, printer, start=True, temp_c=55, duration_h=6, fan_pct=40, dry_run=False):
        """Start or stop enclosed heatbed filament drying via a minimal zero-extrusion `.gcode.3mf`."""
        if not start:
            st = self.get_status(printer, include_plug=False)
            if not st.get("connected"):
                raise AdapterError("Heatbed drying stop unavailable: printer is offline")
            is_busy = bool(st.get("busy")) or str(st.get("state") or "").upper() in BUSY_STATES
            if is_busy and not self._is_active_bed_drying_job(st):
                raise PrinterBusyError(
                    "Refusing to stop active print %r: not a heatbed drying job"
                    % (st.get("subtask_name") or st.get("state") or "running print")
                )
            if dry_run:
                return {"ok": True, "method": "bed_dry", "dry_run": True, "drying": False}
            if not is_busy and not self._is_active_bed_drying_job(st):
                return {"ok": True, "method": "bed_dry", "drying": False, "response": {"ok": True, "noop": True}}
            return {"ok": True, "method": "bed_dry", "drying": False, "response": self.control_print(printer, "stop")}
        self._require_not_busy(printer, "Heatbed drying")
        if not drying_gcode.supports_bed_drying(printer.get("model")):
            raise ValueError("Printer model %r does not have an enclosed chamber for heatbed drying" % (printer.get("model"),))
        eff_bsgui = _effective_bsgui_url(printer)
        if not self._is_direct_lan(printer) and not eff_bsgui:
            raise AdapterError("Heatbed drying requires direct LAN connection or bsgui_url")
        pkg, resp = self._dispatch_drying_3mf(
            printer,
            mode="bed_dry",
            temp_c=temp_c,
            duration_h=duration_h,
            start=True,
            fan_pct=fan_pct,
            dry_run=dry_run,
        )
        if isinstance(resp, dict) and resp.get("transport") == "manual_handoff":
            raise AdapterError("Heatbed drying requires direct LAN connection or a running bsgui service")
        return {
            "ok": True,
            "method": "bed_dry",
            "dry_run": bool(dry_run),
            "drying": True,
            "temp_c": pkg["temp_c"],
            "duration_h": pkg["duration_h"],
            "fan_pct": pkg["fan_pct"],
            "gcode_file": pkg["file"],
            "response": resp,
        }

    def _camera_lock(self, printer_id, cam_id):
        return self._camera_pool._camera_lock(printer_id, cam_id)

    def resolve_camera_source(self, printer, cam=None):
        """Resolve unified camera source descriptor (gateway, Bambu LAN :6000/:322, cloud-discovered LAN, external RTSP/HTTP)."""
        cid = sanitize_camera_id(cam) or "liveview"
        eff = printer
        resolved_pnum = None
        if isinstance(printer, dict) and printer.get("gateway_url"):
            try:
                resolved_pnum = self.resolve_gateway_printer_num(printer)
            except AdapterError:
                eff = dict(printer)
                eff["gateway_url"] = ""
        elif isinstance(printer, dict) and not printer.get("gateway_url") and not (printer.get("ip") or printer.get("lan_ip")):
            if self._is_cloud_printer(printer):
                serial = str(printer.get("serial") or "").strip()
                with self._cloud_hub_lock:
                    hub = self._cloud_hub
                lan_ip = hub.get_lan_ip(serial) if hub is not None else None
                with self._config_lock:
                    code = self._cloud_access_codes.get(serial)
                if lan_ip:
                    eff = dict(printer)
                    eff["ip"] = lan_ip
                    if code:
                        eff["access_code"] = code
        return cloud_camera.resolve_camera_source(eff, cam=cid, printer_num=resolved_pnum)

    def camera_stream_url(self, printer, cam=None):
        """Return direct HTTP(S) proxyable MJPEG stream URL when available (gateway or unauthenticated HTTP MJPEG)."""
        src = self.resolve_camera_source(printer, cam=cam)
        if not src:
            return None
        if src["type"] == "gateway":
            return src["stream_url"]
        if src["type"] == "http_mjpeg" and not src.get("headers"):
            return src["url"]
        return None

    def iter_camera_mjpeg_frames(self, printer, cam=None, timeout=15.0):
        """Yield JPEG frames for any camera source (Bambu LAN :6000/:322, RTSP, HTTP MJPEG/snapshot, gateway)."""
        cid = sanitize_camera_id(cam) or "liveview"
        pid = str((printer or {}).get("id") or "")
        expected_evict_gen = None
        if pid:
            with self._config_lock:
                if pid not in self.by_id:
                    return
                expected_evict_gen = self._camera_pool.evict_gen_for(pid)
        src = self.resolve_camera_source(printer, cam=cid)
        if not src:
            return
        cache_key = (pid, cid)
        yield from self._camera_pool.iter_mjpeg_frames(
            cache_key, src, timeout=timeout, expected_evict_gen=expected_evict_gen,
        )

    def _get_or_start_cam_worker(self, cache_key, src):
        """Return an on-demand lingering RTSPS frame worker (auto-exits after 15s idle)."""
        return self._camera_pool.get_or_start_worker(cache_key, src)

    def fetch_camera_snapshot(self, printer, timeout=5.0, cam=None):
        """Return (jpeg_bytes, timestamp_str) across gateway, direct Bambu LAN, or external RTSP/HTTP cameras."""
        cid = sanitize_camera_id(cam) or "liveview"
        src = self.resolve_camera_source(printer, cam=cid)
        if not src:
            return None, None
        cache_key = (str((printer or {}).get("id") or ""), cid)
        return self._camera_pool.fetch_snapshot(cache_key, src, timeout=timeout)

    def fetch_archive_source(self, printer, archive_id, cache_dir):
        """Download and cache a gateway archive's .gcode.3mf source file locally."""
        if not printer.get("gateway_url") or archive_id is None:
            return None
        aid = str(archive_id).strip()
        if not aid or "/" in aid or "\\" in aid or ".." in aid or not _SAFE_ARCHIVE_ID_RE.fullmatch(aid):
            return None
        cache_root = os.path.realpath(cache_dir)
        os.makedirs(cache_root, exist_ok=True)
        dest = os.path.realpath(os.path.join(cache_root, "archive_%s.gcode.3mf" % aid))
        try:
            if os.path.commonpath([cache_root, dest]) != cache_root:
                return None
        except ValueError:
            return None
        if os.path.isfile(dest) and os.path.getsize(dest) > 1024:
            return dest
        url = "%s/api/v1/archives/%s/source" % (printer["gateway_url"], urllib.parse.quote(aid, safe=""))
        tmp = _unique_tmp(dest)
        try:
            with urllib.request.urlopen(url, timeout=30.0) as resp:
                if resp.getcode() != 200:
                    return None
                with open(tmp, "wb") as fh:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        fh.write(chunk)
            if os.path.isfile(tmp) and os.path.getsize(tmp) > 1024:
                platform_paths.atomic_replace(tmp, dest)
                return dest
        except Exception:
            pass
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return None

    def set_bed_temp(self, printer, target_c):
        caps = (printer or {}).get("capabilities") or {}
        max_c = int(
            caps.get("max_bed_temp_c")
            or printer_capabilities_for_model((printer or {}).get("model")).get("max_bed_temp_c")
            or 100
        )
        t = self._validate_target_temp(target_c, 40, max_c)
        mqtt = self._get_mqtt_client(printer)
        if mqtt is not None:
            try:
                data = mqtt.set_bed_temp(t)
                return {"ok": True, "target": t, "response": data}
            except (cloud_lan.LanPrinterError, cloud_bambu.CloudPrinterError) as e:
                raise AdapterError("set_bed_temp(%d) failed: %s" % (t, e))
        if not printer.get("gateway_url"):
            raise AdapterError("set_bed_temp requires direct LAN, Bambu Cloud MQTT, or gateway connection")
        pnum = self.resolve_gateway_printer_num(printer)
        code, data = self.http.request_json(
            "POST",
            "%s/api/v1/printers/%d/temperature/bed" % (printer["gateway_url"], pnum),
            body={"target": t},
            timeout=30.0,
        )
        if not (200 <= code < 300):
            raise AdapterError("set_bed_temp(%d) failed (%s): %s" % (t, code, data))
        return {"ok": True, "target": t, "response": data}

    def create_preheat_hold(self, printer, file_path, mapping_slots, plate_num=1):
        """Create a manual_start=True queue item on printer_gateway to disarm idle_power_off."""
        if not printer.get("gateway_url"):
            return None
        ams_idxs = [slot_to_gateway_index(s) for s in (mapping_slots or ["A1"])]
        code, data = self.http.request_json(
            "POST",
            "%s/api/v1/queue" % printer["gateway_url"],
            body={
                "file": os.path.abspath(file_path),
                "ams_mapping": ams_idxs,
                "plate": plate_num,
                "manual_start": True,
                "bed_leveling": True,
                "timelapse": False,
            },
            timeout=10.0,
        )
        if not (200 <= code < 300) or not isinstance(data, dict) or data.get("id") is None:
            raise AdapterError("create_preheat_hold failed (%s): %s" % (code, data))
        return data["id"]

    def delete_preheat_hold(self, printer, hold_id):
        if hold_id is None or not printer.get("gateway_url"):
            return {"ok": True}
        code, data = self.http.request_json(
            "DELETE",
            "%s/api/v1/queue/%s" % (printer["gateway_url"], hold_id),
            timeout=10.0,
        )
        if not (200 <= code < 300 or code == 404):
            raise AdapterError("delete_preheat_hold(%s) failed (%s): %s" % (hold_id, code, data))
        return {"ok": True, "deleted": hold_id}

    def write_video_mode(self, printer, mode, job_id):
        """Atomically write optional host video_mode_file (producer contract for external recorders)."""
        vpath = printer.get("video_mode_file")
        if not vpath:
            return None
        vpath = os.path.abspath(os.path.expanduser(vpath))
        os.makedirs(os.path.dirname(vpath) or ".", exist_ok=True)
        payload = {
            "mode": str(mode),
            "job_id": str(job_id),
            "printer_id": printer["id"],
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        tmp = _unique_tmp(vpath)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
        platform_paths.atomic_replace(tmp, vpath)
        return vpath

    def resolve_print_transport(self, printer):
        """Return the active print dispatch transport: 'lan', 'bsgui', or 'manual_handoff'."""
        eff_bsgui = _effective_bsgui_url(printer)
        if self._is_direct_lan(printer) and not eff_bsgui:
            return "lan"
        if eff_bsgui:
            # On a fresh macOS install without a running local bsgui service (and no explicit BSGUI_URL
            # override), resolve to manual_handoff up front so BamBuild skips bed preheat safely!
            if (
                sys.platform == "darwin"
                and eff_bsgui == _MACOS_DEFAULT_BSGUI_URL
                and not str(os.environ.get("BSGUI_URL") or "").strip()
                and not _is_loopback_bsgui_listening(eff_bsgui)
            ):
                return "manual_handoff"
            return "bsgui"
        return "manual_handoff"

    def _dispatch_manual_handoff(self, printer, file_path, plate_num, slicer_engine=None, dry_run=False, remote=False):
        """Stage a durable `.gcode.3mf` copy in `~/.bambuild/handoff/` and open it for manual Send.

        When `remote=True`, never launches a host desktop application — returns a download URL instead.
        """
        src = os.path.abspath(str(file_path))
        if not os.path.isfile(src):
            raise AdapterError("sliced print artifact missing: %s" % src)
        handoff_dir = platform_paths.bambuild_handoff_dir()
        os.makedirs(handoff_dir, exist_ok=True)

        base = os.path.basename(src)
        stem = re.sub(r"(\.gcode)?\.3mf$", "", base, flags=re.I)
        safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")[:64] or ("plate_%d" % int(plate_num or 1))
        stamp = time.strftime("%Y%m%d_%H%M%S")
        ext = ".gcode.3mf" if base.lower().endswith(".gcode.3mf") else ".3mf"
        dest = os.path.join(handoff_dir, "%s_%s%s" % (stamp, safe_stem, ext))
        if os.path.exists(dest):
            dest = os.path.join(handoff_dir, "%s_%s_%s%s" % (stamp, safe_stem, uuid.uuid4().hex[:6], ext))
        # Use copyfile (fresh mtime) and pass keep_path=dest so pruning can never delete this handoff file!
        shutil.copyfile(src, dest)
        _prune_handoff_dir(handoff_dir, max_files=MAX_HANDOFF_FILES, keep_path=dest)

        handoff_filename = os.path.basename(dest)
        handoff_download_url = "/api/desktop/handoff/" + urllib.parse.quote(handoff_filename, safe="")

        is_orca = "orca" in str(slicer_engine or "").strip().lower()
        bc = _find_bambu_connect_binary() if is_orca else None
        bs = _find_bambu_studio_opener()
        if bc:
            target_app = bc
            app_label = "Bambu Connect"
        elif bs:
            target_app = bs
            app_label = "Bambu Studio"
        else:
            target_app = None
            app_label = "your slicer"

        opened = False
        if not dry_run and not remote:
            opened = _open_handoff_file(dest, target_app=target_app)

        if opened:
            detail_msg = "Opened in %s — click Send there to start printing" % app_label
        elif remote:
            detail_msg = (
                "Saved %s — download it and open in Bambu Studio or Bambu Connect to print"
                % handoff_filename
            )
        else:
            detail_msg = (
                "Saved %s (could not launch %s automatically) — click Reveal File and open it in Bambu Studio or Bambu Connect to print"
                % (handoff_filename, app_label)
            )

        return {
            "ok": True,
            "transport": "manual_handoff",
            "handoff_file": dest,
            "handoff_filename": handoff_filename,
            "handoff_download_url": handoff_download_url,
            "handoff_app": app_label,
            "opened": opened,
            "remote": bool(remote),
            "dry_run": bool(dry_run),
            "job": detail_msg,
        }

    def send_print(self, printer, file_path, plate_num, mapping_slots, bed_leveling=True,
                   timelapse=False, skip_objects=None, pre_sliced=True, dry_run=False,
                   slicer_engine=None, remote=False):
        norm_slots = [normalize_bsgui_slot(s) for s in (mapping_slots or [])]
        eff_bsgui = _effective_bsgui_url(printer)
        if self._is_direct_lan(printer) and not eff_bsgui:
            lan = self._get_lan_client(printer)
            live = lan.get_status()
            ams_units = (live or {}).get("ams") or []
            ams_idxs = [slot_to_gateway_index(s, ams_units=ams_units) for s in (norm_slots or ["A1"])]
            use_ams = any(idx != 254 for idx in ams_idxs)
            try:
                return lan.send_print(
                    file_path,
                    plate_num=int(plate_num or 1),
                    ams_mapping=ams_idxs,
                    bed_leveling=bool(bed_leveling),
                    timelapse=bool(timelapse),
                    use_ams=use_ams,
                    dry_run=bool(dry_run),
                )
            except cloud_lan.LanPrinterError as e:
                raise AdapterError("LAN print failed: %s" % e)
        if not eff_bsgui:
            return self._dispatch_manual_handoff(
                printer,
                file_path=file_path,
                plate_num=plate_num,
                slicer_engine=slicer_engine,
                dry_run=dry_run,
                remote=remote,
            )
        args = {
            "file": os.path.abspath(file_path),
            "plate": int(plate_num) if plate_num is not None else None,
            "mapping": norm_slots,
            "bed_leveling": bool(bed_leveling),
            "timelapse": bool(timelapse),
            "skip_objects": list(skip_objects or []),
            "pre_sliced": bool(pre_sliced),
        }
        if slicer_engine:
            args["slicer_engine"] = str(slicer_engine)
        if printer.get("name"):
            args["printer_name"] = printer["name"]
        if printer.get("model"):
            args["printer_model"] = printer["model"]
        try:
            code, data = self.http.request_json(
                "POST",
                "%s/action" % eff_bsgui,
                body={"cmd": "print", "args": args, "dry_run": bool(dry_run)},
                timeout=900.0,
            )
        except AdapterError as exc:
            # Fresh macOS desktop users without a local bsgui LaunchAgent fall back cleanly to manual_handoff
            # (never masking explicit BSGUI_URL overrides or non-default bsgui endpoints!).
            if (
                sys.platform == "darwin"
                and eff_bsgui == _MACOS_DEFAULT_BSGUI_URL
                and not str(os.environ.get("BSGUI_URL") or "").strip()
                and "connection refused" in str(exc).lower()
            ):
                return self._dispatch_manual_handoff(
                    printer,
                    file_path=file_path,
                    plate_num=plate_num,
                    slicer_engine=slicer_engine,
                    dry_run=dry_run,
                    remote=remote,
                )
            raise
        if not (200 <= code < 300) or not isinstance(data, dict) or not data.get("ok"):
            raise AdapterError("bsgui print failed (%s): %s" % (code, (data or {}).get("error") or data))
        return data

    def ams_set_best_effort(self, printer, slot, color_hex=None, vendor=None, preset=None):
        """Best-effort sync of non-RFID tray color/preset to printer via direct LAN MQTT or bsgui."""
        try:
            norm = normalize_bsgui_slot(slot)
            if norm == "Ext":
                return {"ok": False, "skipped": "external"}
            eff_bsgui = _effective_bsgui_url(printer)
            mqtt = self._get_mqtt_client(printer)
            if mqtt is not None and (self._is_cloud_mqtt(printer) or not eff_bsgui):
                live = mqtt.get_status()
                ams_units = (live or {}).get("ams") or []
                uid, tid = parse_ams_slot(norm, ams_units=ams_units)
                mat = None
                if preset:
                    parts = str(preset).strip().split()
                    for tok in parts:
                        if tok.upper() in ("PLA", "PETG", "ABS", "ASA", "TPU", "PA", "PC", "PVA", "HIPS", "PET", "PPS"):
                            mat = tok.upper()
                            break
                    if not mat:
                        mat = str(preset).strip().upper()[:12]
                try:
                    return mqtt.set_ams_filament(
                        uid, tid, color_hex=color_hex, tray_type=mat, tray_sub_brands=preset,
                    )
                except cloud_bambu.CloudPrinterError:
                    if not eff_bsgui:
                        raise
            if not eff_bsgui:
                return {"ok": False, "error": "bsgui_url not configured for ams-set"}
            bs_args = {"slot": norm, "colour": color_hex, "vendor": vendor, "preset": preset}
            if printer.get("name"):
                bs_args["printer_name"] = printer["name"]
            if printer.get("model"):
                bs_args["printer_model"] = printer["model"]
            code, data = self.http.request_json(
                "POST",
                "%s/action" % eff_bsgui,
                body={"cmd": "ams-set", "args": bs_args},
                timeout=30.0,
            )
            return data if 200 <= code < 300 else {"ok": False, "error": str(data)}
        except Exception as e:
            return {"ok": False, "error": str(e)}
