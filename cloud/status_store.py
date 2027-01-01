"""Single source of truth for Bambu Cloud local state files and status reading.

Zero-dependency stdlib module shared by cloud/, gui/, workspace/, agentctl, and
bin/daily-selftest. Never logs or returns tokens or secrets.
"""
import json
import math
import os
import sys
import time

try:
    from bambu_core import platform_paths as _platform_paths
except ImportError:
    _platform_paths = None


def _fallback_status_file():
    env_dir = str(os.environ.get("PRINTER_GATEWAY_DATA_DIR") or "").strip()
    if env_dir:
        return os.path.join(os.path.abspath(os.path.expanduser(env_dir)), "cloud-status.json")
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/printer-gateway/cloud-status.json")
    if sys.platform.startswith("win"):
        local_app = str(os.environ.get("LOCALAPPDATA") or "").strip()
        if local_app:
            return os.path.abspath(os.path.join(local_app, "BamBuild", "gateway", "cloud-status.json"))
    st_dir = str(os.environ.get("BAM_STATE_DIR") or "").strip()
    base = os.path.abspath(os.path.expanduser(st_dir)) if st_dir else os.path.expanduser("~/.bambuild")
    return os.path.join(base, "gateway", "cloud-status.json")


def _fallback_token_file():
    for env_key in ("BAMBU_CLOUD_TOKEN_FILE", "BAMBU_CLOUD_TOKEN"):
        env = str(os.environ.get(env_key) or "").strip()
        if env:
            return os.path.abspath(os.path.expanduser(env))
    legacy = os.path.expanduser("~/.config/bambu-printer/cloud-token.json")
    if sys.platform.startswith("win"):
        cfg_dir = str(os.environ.get("BAM_CONFIG_DIR") or "").strip()
        if cfg_dir:
            return os.path.join(os.path.abspath(os.path.expanduser(cfg_dir)), "cloud-token.json")
        appdata = str(os.environ.get("APPDATA") or "").strip()
        base = os.path.abspath(os.path.join(appdata, "BamBuild")) if appdata else os.path.expanduser("~/AppData/Roaming/BamBuild")
        primary = os.path.join(base, "cloud-token.json")
        if not os.path.isfile(primary) and os.path.isfile(legacy):
            return legacy
        return primary
    return legacy


_DEFAULT_STATUS_FILE = (
    _platform_paths.default_cloud_status_file()
    if _platform_paths is not None
    else _fallback_status_file()
)
DEFAULT_STATUS_FILE = _DEFAULT_STATUS_FILE
_DEFAULT_TOKEN_FILE = (
    _platform_paths.bambu_cloud_token_path()
    if _platform_paths is not None
    else _fallback_token_file()
)
DEFAULT_TOKEN_FILE = _DEFAULT_TOKEN_FILE
DEFAULT_FRESH_S = 400


def status_file():
    """Return the active cloud-status.json path, honoring BAMBU_CLOUD_STATUS."""
    env = os.environ.get("BAMBU_CLOUD_STATUS")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    if DEFAULT_STATUS_FILE != _DEFAULT_STATUS_FILE:
        return os.path.abspath(os.path.expanduser(DEFAULT_STATUS_FILE))
    if _platform_paths is not None:
        return _platform_paths.default_cloud_status_file()
    return _fallback_status_file()


def pushall_trigger_file(status_path=None):
    """Return the want-pushall trigger file sibling to status_path (or status_file())."""
    return os.path.join(os.path.dirname(status_path or status_file()), "want-pushall")


def token_file():
    """Return the active cloud-token.json path, honoring BAMBU_CLOUD_TOKEN_FILE / BAMBU_CLOUD_TOKEN."""
    for env_key in ("BAMBU_CLOUD_TOKEN_FILE", "BAMBU_CLOUD_TOKEN"):
        env = str(os.environ.get(env_key) or "").strip()
        if env:
            return os.path.abspath(os.path.expanduser(env))
    if DEFAULT_TOKEN_FILE != _DEFAULT_TOKEN_FILE:
        return os.path.abspath(os.path.expanduser(DEFAULT_TOKEN_FILE))
    if _platform_paths is not None:
        return _platform_paths.bambu_cloud_token_path()
    return _fallback_token_file()


# Import-time path snapshots for backwards-compatible module attributes
STATUS_FILE = status_file()
TOKEN_FILE = token_file()


def num(v):
    """Parse an integer from numeric/string MQTT fields, returning None when invalid."""
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def read_status_json(path=None):
    """Read and decode cloud-status.json as a dict without freshness/connected filtering, or None."""
    p = path or status_file()
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _validate_raw_entry(entry, max_age_s=DEFAULT_FRESH_S, now=None):
    """Return `entry` if connected, fresh, and carrying non-OFFLINE print.gcode_state; otherwise None."""
    if not isinstance(entry, dict):
        return None
    p = entry.get("print")
    if not isinstance(p, dict) or not entry.get("connected"):
        return None
    gcode_state = str(p.get("gcode_state") or "").strip()
    if not gcode_state or gcode_state.upper() == "OFFLINE":
        return None
    at = entry.get("at")
    if at is None:
        at = 0
    if not isinstance(at, (int, float)) or isinstance(at, bool) or not math.isfinite(at):
        return None
    t = now if now is not None else time.time()
    if max_age_s is not None and (t - at) > max_age_s:
        return None
    return entry


def read_raw_status(path=None, max_age_s=DEFAULT_FRESH_S, now=None):
    """Read cloud-status.json and return the raw dict when connected, fresh, and carrying gcode_state.

    Returns None when missing, malformed, disconnected, stale (age > max_age_s), or missing print.gcode_state.
    """
    c = read_status_json(path)
    return _validate_raw_entry(c, max_age_s=max_age_s, now=now)


def read_raw_status_for_device(dev_id, path=None, max_age_s=DEFAULT_FRESH_S, now=None):
    """Read cloud-status.json strictly for `dev_id` (fail closed: returns None on mismatch/missing/stale).

    Prefers the per-serial `devices[dev_id]` map; falls back to the legacy top-level projection
    only when the top-level `device_id` / `print.dev_id` equals `dev_id`.
    """
    want = str(dev_id or "").strip()
    if not want:
        return None
    c = read_status_json(path)
    if isinstance(c, dict):
        devices = c.get("devices")
        if isinstance(devices, dict) and want in devices:
            entry = devices.get(want)
            if isinstance(entry, dict):
                # Inherit token_expires_at from outer envelope if not repeated per device
                merged = dict(entry)
                if "token_expires_at" not in merged and "token_expires_at" in c:
                    merged["token_expires_at"] = c.get("token_expires_at")
                if "connected" not in merged and "connected" in c:
                    merged["connected"] = c.get("connected")
                return _validate_raw_entry(merged, max_age_s=max_age_s, now=now)
            return None
    top = read_raw_status(path=path, max_age_s=max_age_s, now=now)
    if not isinstance(top, dict):
        return None
    top_dev = str(top.get("device_id") or (top.get("print") or {}).get("dev_id") or "").strip()
    if top_dev != want:
        return None
    return top


def is_device_explicitly_offline(dev_id, path=None, max_age_s=DEFAULT_FRESH_S, now=None):
    """True if cloud-status.json holds a fresh report for `dev_id` whose gcode_state is explicitly OFFLINE.

    Unlike `read_raw_status_for_device`, this inspects fresh entries even when `connected=False`
    (which `bambu_cloud.py watch` sets when a device reports `gcode_state == "OFFLINE"`).
    """
    want = str(dev_id or "").strip()
    if not want:
        return False
    c = read_status_json(path)
    if not isinstance(c, dict):
        return False
    t = now if now is not None else time.time()
    entry = None
    devices = c.get("devices")
    if isinstance(devices, dict) and want in devices and isinstance(devices.get(want), dict):
        entry = devices[want]
    else:
        top_dev = str(c.get("device_id") or (c.get("print") or {}).get("dev_id") or "").strip()
        if top_dev == want:
            entry = c
    if not isinstance(entry, dict):
        return False
    at = entry.get("at")
    if at is None:
        at = 0
    if not isinstance(at, (int, float)) or isinstance(at, bool) or not math.isfinite(at):
        return False
    if max_age_s is not None and (t - at) > max_age_s:
        return False
    p = entry.get("print")
    return isinstance(p, dict) and str(p.get("gcode_state") or "").upper() == "OFFLINE"


def list_fresh_devices(path=None, max_age_s=DEFAULT_FRESH_S, now=None):
    """Return `{dev_id: raw_entry}` for every fresh, connected device in cloud-status.json."""
    c = read_status_json(path)
    if c is None:
        return {}
    out = {}
    devices = c.get("devices")
    if isinstance(devices, dict):
        for dev_id, entry in devices.items():
            did = str(dev_id or "").strip()
            if not did or not isinstance(entry, dict):
                continue
            merged = dict(entry)
            if "token_expires_at" not in merged and "token_expires_at" in c:
                merged["token_expires_at"] = c.get("token_expires_at")
            if "connected" not in merged and "connected" in c:
                merged["connected"] = c.get("connected")
            valid = _validate_raw_entry(merged, max_age_s=max_age_s, now=now)
            if valid is not None:
                out[did] = valid
    top_dev = str(c.get("device_id") or (c.get("print") or {}).get("dev_id") or "").strip()
    if top_dev and top_dev not in out:
        valid_top = _validate_raw_entry(c, max_age_s=max_age_s, now=now)
        if valid_top is not None:
            out[top_dev] = valid_top
    return out


def load_token(path=None):
    """Read and decode cloud-token.json."""
    with open(path or token_file(), encoding="utf-8") as f:
        return json.load(f)


def request_pushall(status_path=None):
    """Touch want-pushall next to status_path so bambu_cloud.py watch sends an immediate pushall."""
    trigger = pushall_trigger_file(status_path)
    try:
        os.makedirs(os.path.dirname(trigger) or ".", exist_ok=True)
        with open(trigger, "w", encoding="utf-8") as f:
            f.write(str(time.time()))
    except OSError:
        pass
